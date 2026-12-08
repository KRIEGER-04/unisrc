import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
import wave

TOOLS = Path(__file__).resolve().parents[1] / "tools/docget"


class BundleTest(unittest.TestCase):
    def test_all_local_profiles_and_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".obsidian").mkdir()
            (root / "take.txt").write_text("Operator transcript")
            (root / "second.txt").write_text("Context")
            (root / "post.md").write_text(
                "---\ntweet_url: https://x.com/example/status/123456\n---\n\nPost fixture."
            )
            (root / "clip.vtt").write_text(
                "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nA caption.\n"
            )
            import base64

            (root / "pixel.png").write_bytes(
                base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aGZkAAAAASUVORK5CYII="
                )
            )
            with wave.open(str(root / "clip.wav"), "wb") as f:
                f.setparams((1, 1, 8000, 0, "NONE", ""))
                f.writeframes(bytes(80))
            # Tiny one-page PDF with a text layer and valid xref offsets.
            stream = (
                b"BT /F1 10 Tf 20 50 Td (" + b"Synthetic source text " * 8 + b") Tj ET"
            )
            objects = [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 2500 100] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                b"<< /Length "
                + str(len(stream)).encode()
                + b" >>\nstream\n"
                + stream
                + b"\nendstream",
            ]
            pdf = bytearray(b"%PDF-1.4\n")
            offsets = [0]
            for i, obj in enumerate(objects, 1):
                offsets.append(len(pdf))
                pdf.extend(str(i).encode() + b" 0 obj\n" + obj + b"\nendobj\n")
            start = len(pdf)
            pdf.extend(
                b"xref\n0 6\n0000000000 65535 f \n"
                + b"".join(f"{v:010d} 00000 n \n".encode() for v in offsets[1:])
                + f"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n{start}\n%%EOF\n".encode()
            )
            (root / "paper.pdf").write_bytes(pdf)
            for profile, source, key in [
                ("document", "paper.pdf", "pdf"),
                ("document", "post.md", "markdown"),
                ("tweet", "post.md", "123456"),
                ("youtube", "clip.vtt", "Abcdef_1234"),
                ("image", "pixel.png", "image"),
                ("audio", "clip.wav", "audio"),
                ("article", "take.txt", "article"),
            ]:
                with self.subTest(profile=profile, source=source):
                    desc = {
                        "profile": profile,
                        "source": source,
                        "source_id": key,
                        "attachments": ["take.txt", "second.txt"]
                        if source != "take.txt"
                        else [],
                    }
                    if profile == "article":
                        desc.update(
                            source_url="https://example.org/article",
                            captured_at="2000-01-01T00:00:00+00:00",
                        )
                    if profile == "youtube":
                        desc.update(language="en", caption_source="creator")
                    descriptor = root / "bundle.json"
                    descriptor.write_text(json.dumps(desc))
                    args = [
                        TOOLS,
                        "machine",
                        "bundle",
                        "--vault-id",
                        "fixture",
                        "--request-id",
                        key,
                        "--policy-ref",
                        "private",
                        descriptor,
                    ]
                    first = subprocess.run(
                        args, cwd=root, capture_output=True, timeout=45
                    )
                    self.assertEqual(first.returncode, 0, first.stdout)
                    r = json.loads(first.stdout)
                    self.assertEqual(
                        json.loads(subprocess.check_output(args, cwd=root)), r
                    )
                    self.assertEqual(r["outputs"][0]["role"], "original_document")
                    self.assertEqual(r["outputs"][-1]["role"], "normalized_note")
                    for item in r["outputs"]:
                        self.assertEqual(
                            "sha256:"
                            + hashlib.sha256(
                                (root / item["snapshot_path"]).read_bytes()
                            ).hexdigest(),
                            item["sha256"],
                        )
                    if source == "paper.pdf" and shutil.which("pdftotext"):
                        self.assertEqual(r["coverage"], "text_layer")
