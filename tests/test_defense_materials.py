"""Exercise the portable G07 release check, including changes under a newly pinned file digest."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
import sys
from zipfile import ZipFile

import pytest

from scripts import verify_defense_materials as materials


def test_portable_release_check_needs_no_site_packages_or_working_directory(tmp_path):
    command = [sys.executable, "-I", "-B", "-S", str(Path(materials.__file__).resolve()), "--json"]
    result = json.loads(subprocess.check_output(command, cwd=tmp_path))
    assert not list(tmp_path.iterdir())
    assert result == {
        "files_sha256": materials.FILES, "tables_sha256": materials.TABLES_SHA256,
        "word_tables": 9, "word_cells": 342, "slides": 13, "speech_seconds": 548,
        "slide_tables": 9, "chart_points": 7, "source_data_recomputed": False,
    }


@pytest.fixture
def docs(monkeypatch, tmp_path):
    for name in (*materials.FILES, "G07论文方法与开发结果.md", "G07答辩讲稿.md"):
        shutil.copyfile(materials.DOCS / name, tmp_path / name)
    monkeypatch.setattr(materials, "DOCS", tmp_path)
    return tmp_path


@pytest.mark.parametrize(("filename", "target"), [
    ("G07论文方法与开发结果.md", "58.8% | 4.813"),
    ("G07答辩讲稿.md", "09　5:20"),
    ("G07答辩讲稿.md", "各位老师好"),
    ("MDT-G07-defense.pdf", "%PDF"),
    ("MDT-G07-defense.pptx", "PK"),
    ("MDT-G07-chapters.pdf", "%PDF"),
    ("MDT-G07-chapters.docx", "PK"),
])
def test_changed_files_never_print_partial_results_or_private_text(docs, filename, target, capsys):
    path = docs / filename
    raw = path.read_bytes()
    assert target.encode() in raw
    path.write_bytes(raw.replace(target.encode(), b"private-example", 1))
    with pytest.raises(SystemExit) as exc:
        materials.main(["--json"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert not captured.out and "核对失败" in captured.err
    assert not any(value in captured.err for value in ("private-example", str(docs), "Traceback"))


def replace_member(raw, member, edit):
    result = BytesIO()
    with ZipFile(BytesIO(raw)) as source, ZipFile(result, "w") as target:
        assert member in source.namelist()
        for part in source.infolist():
            data = source.read(part)
            if part.filename == member:
                changed = edit(data)
                assert changed != data
                data = changed
            target.writestr(part, data)
    return result.getvalue()


@pytest.mark.parametrize(("part", "old", "new", "error"), [
    ("ppt/slides/slide8.xml", b">420<", b">421<", "触发构成"),
    ("ppt/slides/charts/chart1.xml", b"0.588114", b"0.588115", "缓存与工作簿"),
    ("ppt/slides/charts/chart2.xml", b"$A$5", b"$A$6", "引用范围"),
    ("ppt/slides/charts/embeddings/package2.xlsx", b">117<", b">116<", "缓存与工作簿"),
    ("ppt/notesSlides/notesSlide7.xml", b"58.8%", b"58.9%", "逐页讲稿"),
    ("word/document.xml", b"4.813", b"4.814", "Word 表格"),
])
def test_new_file_hash_alone_cannot_mask_table_chart_or_notes_drift(docs, monkeypatch, part, old, new, error):
    def change(data):
        if part.endswith(".xlsx"):
            return replace_member(data, "xl/worksheets/sheet1.xml", lambda xml: xml.replace(old, new))
        return data.replace(old, new)

    name = "MDT-G07-chapters.docx" if part.startswith("word/") else "MDT-G07-defense.pptx"
    path = docs / name
    changed = replace_member(path.read_bytes(), part, change)
    path.write_bytes(changed)
    monkeypatch.setitem(materials.FILES, name, sha256(changed).hexdigest())
    with pytest.raises(materials.Mismatch, match=error):
        materials.verify(docs)
