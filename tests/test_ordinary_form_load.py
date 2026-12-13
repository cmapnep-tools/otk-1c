import struct
import tempfile
import unittest
from pathlib import Path

from otk_1c.errors import InfraError
from otk_1c.probes import build, ordinary_form


def block(data):
    size = len(data)
    return f"\r\n{size:08x} {size:08x} 7fffffff \r\n".encode() + data


def packed(value):
    header = block(bytes(20) + "form\0".encode("utf-16-le"))
    name = 16 + 31 + 12
    directory = struct.pack("<III", name, name + len(header), 0x7fffffff)
    return struct.pack("<4I", 0x7fffffff, 512, 0, 0) + block(directory) + header + block(value)


class OrdinaryFormLoad(unittest.TestCase):
    def test_select_descriptor_once(self):
        for root in ("Documents/D/Forms/F", "Catalogs/C/Forms/F", "CommonForms/F"):
            for paths in (["Form.bin"], ["Form/form"], ["Form/Module.bsl"], ["Form.xml"],
                          ["Form.bin", "Form/form", "Form/Module.bsl"]):
                with self.subTest(root=root, paths=paths):
                    self.assertEqual(build._load_list([("M", root + "/Ext/" + x) for x in paths]), [root + ".xml"])
            for status, path in (("R", "Form.bin"), ("D", "Form/form"), ("M", "Unknown.xml")):
                self.assertIsNone(build._load_list([(status, root + "/Ext/" + path)]))
        other = "Documents/D/Ext/Form.bin"
        self.assertEqual(build._load_list([("M", other)]), [other])

    def test_binary_and_shadow_agree_before_both_load_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ext = root / "CommonForms/F/Ext"
            (ext / "Form").mkdir(parents=True)
            blob, shadow = ext / "Form.bin", ext / "Form/form"
            blob.write_bytes(packed(b"current"))
            for contents in (["CommonForms/F/Ext/Form.xml"], None):
                shadow.write_bytes(b"current")
                ordinary_form.validate_load(root, contents)
                for bad in (b"old", b"current\0"):
                    shadow.write_bytes(bad)
                    with self.assertRaises(InfraError):
                        ordinary_form.validate_load(root, contents)
            shadow.write_bytes(b"current")
            blob.unlink()
            with self.assertRaises(InfraError):
                ordinary_form.validate_load(root, None)

    def test_corrupt_cycle_and_nested_shadow_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            (ext / "Form").mkdir()
            (ext / "Form/form").write_bytes(b"x")
            data = packed(b"x")
            blob = ext / "Form.bin"
            for bad in (b"corrupt", data[:-1], data[:16] + b"\r\n0000000c 00000000 00000010 \r\n" + data[47:]):
                blob.write_bytes(bad)
                with self.assertRaises(InfraError):
                    ordinary_form.verify(ext)
            blob.write_bytes(data)
            (ext / "Form/unknown").mkdir()
            with self.assertRaises(InfraError):
                ordinary_form.verify(ext)

    def test_only_exact_final_page_padding_is_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            (ext / "Form").mkdir()
            blob = packed(b"abc").replace(b"00000003 00000003", b"00000003 00000005") + bytes(2)
            (ext / "Form.bin").write_bytes(blob)
            shadow = ext / "Form/form"
            for value in (b"abc", b"abc" + bytes(2)):
                shadow.write_bytes(value)
                ordinary_form.verify(ext)
            for value in (b"abc" + bytes(1), b"abc" + bytes(3), b"abcXX"):
                shadow.write_bytes(value)
                with self.assertRaises(InfraError):
                    ordinary_form.verify(ext)

    def test_managed_module_and_binary_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            ext = Path(tmp)
            (ext / "Form.bin").write_bytes(packed(b"current"))
            ordinary_form.verify(ext)
            (ext / "Form.bin").unlink()
            (ext / "Form").mkdir()
            (ext / "Form/Module.bsl").write_text("module", encoding="utf-8")
            with self.assertRaises(InfraError):
                ordinary_form.verify(ext)
            (ext / "Form.xml").write_text("<Form/>", encoding="utf-8")
            ordinary_form.verify(ext)
