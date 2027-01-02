from pathlib import Path
import xml.etree.ElementTree as et

from neurodesk.neurodesk import neurodesk_xml


def test_neurodesk_xml_inserts_merge_file_once_and_preserves_existing_menus(tmp_path):
    xml = Path("test/test_lxde-applications.menu").resolve(strict=True)
    original_menus = [
        node.findtext("Name") for node in et.parse(xml).getroot().findall("Menu")
    ]

    newxml = tmp_path / "new.xml"
    neurodesk_xml(xml, newxml)

    root = et.parse(newxml).getroot()
    merge_files = [node.text for node in root.findall("MergeFile")]
    assert merge_files.count("neurodesk-applications.menu") == 1
    assert [node.findtext("Name") for node in root.findall("Menu")] == original_menus

    # Re-running on an already-patched menu must be idempotent.
    second = tmp_path / "second.xml"
    neurodesk_xml(newxml, second)
    assert second.read_text() == newxml.read_text()
