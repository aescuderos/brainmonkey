import io
import json
import queue
import sys
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent / ".deps"))

from pypdf import PdfReader
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader

import local_tools
import qwen_cli as cli
import tui


class LocalToolsTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.approvals = []

    def approve(self, operation, detail):
        self.approvals.append((operation, detail))
        return True

    def call(self, name, args, authorize=None):
        if name in ("leer_libro", "gestionar_pdf"):
            broker = cli.plugin_io.BinaryReader(authorize or self.approve, args, cli.PLUGINS[name])
            return json.loads(cli.plugin_manager.run(cli.PLUGINS[name], args, broker.call))
        return local_tools.execute(name, args, authorize or self.approve)

    def test_file_read_requires_permission_and_never_writes(self):
        path = self.root / "example.txt"
        path.write_text("hola " + "x" * 7000, encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(PermissionError):
            local_tools.execute("leer_archivo", {"ruta": str(path)}, lambda *_: False)
        result = self.call("leer_archivo", {"ruta": str(path)})
        self.assertEqual(self.approvals, [("read", str(path))])
        self.assertEqual(result["siguiente_inicio"], 6000)
        self.assertEqual(self.call("leer_archivo", {"ruta": str(path), "inicio": 6000})["contenido"], "x" * 1005)
        self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(ValueError):
            self.call("leer_archivo", {"ruta": "relative.txt"})

    def test_create_merge_reorder_and_annotate_without_overwriting(self):
        first = self.root / "first.pdf"
        second = self.root / "second.pdf"
        merged = self.root / "merged.pdf"
        annotated = self.root / "annotated.pdf"
        self.call("gestionar_pdf", {"accion": "crear", "destino": str(first), "texto": "Primera página"})
        self.call("gestionar_pdf", {"accion": "crear", "destino": str(second), "texto": "Segunda página"})
        original = first.read_bytes()
        self.call("gestionar_pdf", {
            "accion": "paginas", "destino": str(merged),
            "paginas": [{"ruta": str(second), "pagina": 1}, {"ruta": str(first), "pagina": 1}],
        })
        result = self.call("gestionar_pdf", {"accion": "leer", "ruta": str(merged), "cantidad": 2})
        self.assertEqual(result["paginas_totales"], 2)
        self.assertIn("Segunda página", result["paginas"][0]["texto"])
        self.assertIn("Primera página", result["paginas"][1]["texto"])
        self.call("gestionar_pdf", {
            "accion": "anotar", "ruta": str(first), "destino": str(annotated), "pagina": 1, "texto": "Nota española",
        })
        self.assertIn("Nota española", PdfReader(annotated).pages[0].extract_text())
        self.assertEqual(first.read_bytes(), original)
        with self.assertRaises(FileExistsError):
            self.call("gestionar_pdf", {"accion": "crear", "destino": str(first), "texto": "overwrite"})
        self.assertEqual(first.read_bytes(), original)

    def test_write_permission_denied_creates_nothing(self):
        output = self.root / "denied.pdf"
        seen = []
        with self.assertRaises(PermissionError):
            self.call("gestionar_pdf", {
                "accion": "crear", "destino": str(output), "texto": "Private text",
            }, lambda action, detail: seen.append((action, detail)) or False)
        self.assertFalse(output.exists())
        self.assertEqual(seen[0][0], "write")
        self.assertIn("Private text", seen[0][1])
        self.assertIn(str(output), seen[0][1])

    def test_file_symlink_is_resolved_before_confirmation_and_fd_is_pinned(self):
        original = self.root / "original.txt"
        other = self.root / "other.txt"
        link = self.root / "link.txt"
        original.write_text("approved")
        other.write_text("not approved")
        link.symlink_to(original)

        def authorize(operation, detail):
            self.assertEqual(detail, str(original))
            original.rename(self.root / "moved.txt")
            original.symlink_to(other)
            return True

        result = local_tools.execute("leer_archivo", {"ruta": str(link)}, authorize)
        self.assertEqual(result["contenido"], "approved")

    def test_destination_created_after_approval_cannot_be_overwritten(self):
        output = self.root / "race.pdf"

        def authorize(operation, detail):
            output.write_bytes(b"existing")
            return True

        with self.assertRaises(FileExistsError):
            self.call("gestionar_pdf", {
                "accion": "crear", "destino": str(output), "texto": "Text",
            }, authorize)
        self.assertEqual(output.read_bytes(), b"existing")

    def test_create_markdown_is_authorized_and_cannot_overwrite(self):
        destination = self.root / "notes.md"
        text = "# Notes\n\nHola **monos**.\n"
        self.call("crear_markdown", {"destino": str(destination), "texto": text})
        self.assertEqual(destination.read_text(encoding="utf-8"), text)
        self.assertEqual(self.approvals[0][0], "write")
        self.assertIn(str(destination), self.approvals[0][1])
        self.assertIn("Hola **monos**", self.approvals[0][1])
        with self.assertRaises(FileExistsError):
            self.call("crear_markdown", {"destino": str(destination), "texto": "replace"})
        self.assertEqual(destination.read_text(encoding="utf-8"), text)
        with self.assertRaises(ValueError):
            self.call("crear_markdown", {"destino": str(self.root / "wrong.txt"), "texto": text})
        denied = self.root / "denied.md"
        with self.assertRaises(PermissionError):
            local_tools.execute("crear_markdown", {"destino": str(denied), "texto": text}, lambda *_: False)
        self.assertFalse(denied.exists())
        raced = self.root / "race.md"
        def race(*_):
            raced.write_text("existing")
            return True
        with self.assertRaises(FileExistsError):
            local_tools.execute("crear_markdown", {"destino": str(raced), "texto": text}, race)
        self.assertEqual(raced.read_text(), "existing")

    def test_fb2_read_is_authorized_chunked_and_read_only(self):
        path = self.root / "book.fb2"
        path.write_text('<?xml version="1.0"?><FictionBook xmlns="http://www.gribuser.ru/xml/fictionbook/2.0">'
                        '<body><section><p>' + "A" * 6500 + '</p><p>Final</p></section></body>'
                        '<binary id="image">IGNORE</binary></FictionBook>', encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(PermissionError):
            self.call("leer_libro", {"ruta": str(path)}, lambda *_: False)
        first = self.call("leer_libro", {"ruta": str(path)})
        self.assertEqual(first["contenido"], "A" * 6000)
        self.assertEqual(first["siguiente_inicio"], 6000)
        second = self.call("leer_libro", {"ruta": str(path), "inicio": 6000})
        self.assertEqual(second["contenido"], "A" * 500 + "\n\nFinal")
        self.assertIsNone(second["siguiente_inicio"])
        self.assertEqual(path.read_bytes(), before)

    def test_epub_uses_spine_order_and_does_not_follow_external_entities(self):
        path = self.root / "book.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("META-INF/container.xml", '<container><rootfiles>'
                             '<rootfile full-path="OPS/book.opf"/></rootfiles></container>')
            archive.writestr("OPS/book.opf", '<package><metadata><title>Example</title></metadata>'
                             '<manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/>'
                             '<item id="b" href="b.xhtml" media-type="application/xhtml+xml"/></manifest>'
                             '<spine><itemref idref="b"/><itemref idref="a"/></spine></package>')
            archive.writestr("OPS/a.xhtml", "<html><body><p>Second</p></body></html>")
            archive.writestr("OPS/b.xhtml", "<html><head><title>Ignore</title></head>"
                             "<body><p>First &amp; foremost</p><script>hidden</script></body></html>")
            archive.writestr("META-INF/encryption.xml", '<encryption>'
                             '<CipherReference URI="OPS/font.otf"/></encryption>')
        result = self.call("leer_libro", {"ruta": str(path)})
        self.assertEqual(result["contenido"], "First & foremost\n\nSecond")
        self.assertEqual(result["metadatos"]["title"], "Example")
        self.assertEqual(self.approvals, [("read", str(path))])
        malicious = self.root / "malicious.fb2"
        malicious.write_text('<!DOCTYPE x [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                             '<FictionBook><body><p>&x;</p></body></FictionBook>')
        with self.assertRaisesRegex(ValueError, "EntitiesForbidden"):
            self.call("leer_libro", {"ruta": str(malicious)})

    def test_epub_rejects_encrypted_book_content(self):
        path = self.root / "protected.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("META-INF/container.xml", '<container><rootfile full-path="book.opf"/></container>')
            archive.writestr("book.opf", '<package><manifest><item id="a" href="body.xhtml" '
                             'media-type="application/xhtml+xml"/></manifest>'
                             '<spine><itemref idref="a"/></spine></package>')
            archive.writestr("META-INF/encryption.xml", '<encryption><CipherReference URI="body.xhtml"/>'
                             '</encryption>')
            archive.writestr("body.xhtml", "<p>Not readable</p>")
        with self.assertRaisesRegex(ValueError, "DRM-protected"):
            self.call("leer_libro", {"ruta": str(path)})

    def test_ebook_reports_missing_isolation_and_invalid_arguments(self):
        path = self.root / "book.epub"
        path.write_bytes(b"not an epub")
        with patch("plugin_manager.shutil.which", return_value=None):
            with self.assertRaisesRegex(ValueError, "bubblewrap"):
                self.call("leer_libro", {"ruta": str(path)})
        with self.assertRaisesRegex(ValueError, "offset"):
            self.call("leer_libro", {"ruta": str(path), "inicio": -1})
        with self.assertRaisesRegex(ValueError, "Supported ebook"):
            self.call("leer_libro", {"ruta": str(self.root / "book.zip")})

    def test_bad_kindle_files_and_epub_path_escape_are_reported(self):
        for extension in ("mobi", "azw3"):
            path = self.root / f"bad.{extension}"
            path.write_bytes(b"not a kindle book")
            with self.subTest(extension=extension), self.assertRaisesRegex(ValueError, "Could not read the ebook"):
                self.call("leer_libro", {"ruta": str(path)})
        path = self.root / "escape.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("META-INF/container.xml", '<container><rootfile full-path="OPS/book.opf"/></container>')
            archive.writestr("OPS/book.opf", '<package><manifest><item id="a" href="../../secret" '
                             'media-type="application/xhtml+xml"/></manifest>'
                             '<spine><itemref idref="a"/></spine></package>')
        with self.assertRaisesRegex(ValueError, "escapes the archive"):
            self.call("leer_libro", {"ruta": str(path)})

    def test_new_tools_request_permission_in_worker_and_can_be_disabled(self):
        book = self.root / "book.fb2"
        book.write_text("<FictionBook><body><section><p>Book content</p></section></body></FictionBook>")
        destination = self.root / "notes.md"
        for name, args in (
            ("leer_libro", {"ruta": str(book)}),
            ("crear_markdown", {"destino": str(destination), "texto": "# Created"}),
        ):
            with self.subTest(name=name):
                class Events:
                    def __init__(self):
                        self.items = []

                    def put(self, item):
                        self.items.append(item)
                        if item[0] == "local_permission":
                            item[2][2].put(True)

                events = Events()
                calls = [
                    {"role": "assistant", "tool_calls": [{"function": {"name": name, "arguments": args}}]},
                    {"role": "assistant", "content": "Done"},
                ]
                with patch("tui.cli.chat", side_effect=calls) as chat:
                    tui.run_worker("session", [], "Question", events, threading.Event())
                advertised = [tool["function"]["name"] for tool in chat.call_args_list[0].kwargs["tools"]]
                self.assertIn(name, advertised)
                permission = next(item[2] for item in events.items if item[0] == "local_permission")
                self.assertEqual(permission[0], "read" if name == "leer_libro" else "write")
                result = next(item[2] for item in events.items if item[0] == "complete")
                tool_result = json.loads(next(item["content"] for item in result[0] if item["role"] == "tool"))
                if name == "leer_libro":
                    self.assertEqual(tool_result["contenido"], "Book content")
                else:
                    self.assertEqual(destination.read_text(), "# Created")
                with patch("builtins.input") as confirm:
                    disabled = cli.execute_tool({"function": {"name": name, "arguments": args}},
                                                confirm=confirm, enabled_tools=set())
                self.assertIn("disabled", disabled)
                confirm.assert_not_called()

    def test_pdf_form_can_be_filled_on_a_copy(self):
        source = self.root / "form.pdf"
        output = self.root / "filled.pdf"
        document = canvas.Canvas(str(source))
        document.acroForm.textfield(name="name", x=50, y=700, width=200, height=20)
        document.showPage()
        document.save()
        self.call("gestionar_pdf", {
            "accion": "formulario", "ruta": str(source), "destino": str(output), "campos": {"name": "Adrian"},
        })
        self.assertEqual(PdfReader(output).get_fields()["name"]["/V"], "Adrian")
        self.assertNotEqual(PdfReader(source).get_fields()["name"].get("/V"), "Adrian")

    def test_ocr_extracts_text_from_image_pdf(self):
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new("RGB", (1200, 300), "white")
        ImageDraw.Draw(image).text((40, 70), "HOLA MUNDO", fill="black",
                                   font=ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 96))
        source = self.root / "scan.pdf"
        document = canvas.Canvas(str(source), pagesize=(600, 150))
        document.drawImage(ImageReader(image), 0, 0, width=600, height=150)
        document.showPage()
        document.save()
        result = self.call("gestionar_pdf", {"accion": "ocr", "ruta": str(source), "idioma": "spa"})
        self.assertIn("HOLA MUNDO", result["paginas"][0]["texto"].upper())
        self.assertEqual([item[0] for item in self.approvals], ["read"])

    def test_disabled_local_tools_do_not_ask_for_permission(self):
        path = self.root / "example.txt"
        path.write_text("secret")
        call = {"function": {"name": "leer_archivo", "arguments": {"ruta": str(path)}}}
        with patch("builtins.input") as confirm:
            result = cli.execute_tool(call, confirm=confirm, enabled_tools=set())
        self.assertIn("disabled", result)
        confirm.assert_not_called()

    def test_worker_requests_explicit_permission_and_returns_content(self):
        path = self.root / "example.txt"
        path.write_text("hello", encoding="utf-8")

        class Events:
            def __init__(self):
                self.items = []

            def put(self, item):
                self.items.append(item)
                if item[0] == "local_permission":
                    item[2][2].put(True)

        events = Events()
        calls = [
            {"role": "assistant", "tool_calls": [
                {"function": {"name": "leer_archivo", "arguments": {"ruta": str(path)}}}
            ]},
            {"role": "assistant", "content": "Done"},
        ]
        with patch("tui.cli.chat", side_effect=calls):
            tui.run_worker("session", [], "Question", events, threading.Event())
        permission = next(item[2] for item in events.items if item[0] == "local_permission")
        self.assertEqual(permission[:2], ("read", str(path)))
        complete = next(item[2] for item in events.items if item[0] == "complete")
        result = next(item for item in complete[0] if item["role"] == "tool")
        self.assertEqual(json.loads(result["content"])["contenido"], "hello")


if __name__ == "__main__":
    unittest.main()
