"""Check the G07 release offline. Requires only the Python standard library."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
from xml.etree import ElementTree as ET
from zipfile import ZipFile


DOCS = Path(__file__).resolve().parents[1] / "docs"
# Verify release bytes before opening Office packages. The PDFs are compared by digest only.
FILES = {
    "MDT-G07-defense.pptx": "92c9baf415f9c1daee76afc0bebf33b664293e6d49511b4ee9be9ea29983d5ba",
    "MDT-G07-defense.pdf": "a2d887e735e1800f2bc27ca2c07cf369b59bc80642867c57d2c017961b5f9052",
    "MDT-G07-chapters.docx": "23d9b01c3039c4a60298e0ffa507e6011218d5d565abb9bf0dc308987bd469f8",
    "MDT-G07-chapters.pdf": "731136944f185fb461b76b96439161b690e22a1ad7a0842eceff4a3b6cce4940"
}
# Same canonical JSON digest as verify_thesis_evidence.py with both sets of originals.
TABLES_SHA256 = "9313350eade4135d634dde874ed966869a8c9f3739a3d73e212fcef364d6af47"
SECTIONS = ("behavior", "workload", "triggers", "decisions", "sources", "recency", "windows", "pilot", "usage")


class Mismatch(ValueError):
    """Only fixed diagnostic labels may appear on the command line."""


def require(ok, message):
    if not ok:
        raise Mismatch(message)


def text(node):
    return "".join(t.text or "" for t in node.iterfind(".//{*}t"))


def native_tables(xml):
    return [[[text(cell) for cell in row.findall("{*}tc")] for row in tbl.findall("{*}tr")]
            for tbl in xml.findall(".//{*}tbl")]


def paper_tables(draft, word):
    # Word may wrap a long header or identifier inside a cell.
    def compact(values):
        return [["".join(c.split()) for c in row] for row in values]

    blocks = re.findall(r"^<!-- G07 (\w+) -->\n(.*?)\n<!-- /G07 \1 -->$", draft, re.M | re.S)
    require(tuple(name for name, _ in blocks) == SECTIONS, "论文表格区块缺失、重复或次序不符")
    encoded = json.dumps(dict(blocks), ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    require(sha256(encoded).hexdigest() == TABLES_SHA256, "论文表格与原件复算摘要不符")
    tables = native_tables(ET.fromstring(word.read("word/document.xml")))
    require(len(tables) == len(blocks), "Word 表数不符")
    result = {}
    for (key, body), table in zip(blocks, tables, strict=True):
        rows = [line.strip("|").split("|") for line in body.splitlines() if line.startswith("|")]
        rows = [[c.strip().strip("`") for c in row] for i, row in enumerate(rows) if i != 1]
        require(compact(table) == compact(rows), "Word 表格与论文源稿不符")
        result[key] = rows[1:]
    return result, sum(len(row) for table in tables for row in table)


def check_chart(deck, chart_id, categories, numbers, unit):
    """Compare caches, referenced ranges and cells in the pinned export layout."""
    chart = ET.fromstring(deck.read(f"ppt/slides/charts/chart{chart_id}.xml"))
    series, = chart.findall(".//{*}ser")
    label = chart.find(".//{*}dLbls/{*}numFmt")
    require(label.get("formatCode") == unit, "图表单位不符")
    part = "package.xlsx" if chart_id == 1 else "package2.xlsx"
    with ZipFile(BytesIO(deck.read("ppt/slides/charts/embeddings/" + part))) as book:
        sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
    cells = {c.get("r"): c.findtext("{*}v") if c.get("t") == "n" else text(c)
             for c in sheet.findall(".//{*}c")}
    for field, column, expected in (("cat", "A", categories), ("val", "B", numbers)):
        ref = series.find("{*}" + field)
        formula = "'Chart Data'!$%s$2:$%s$%d" % (column, column, len(expected) + 1)
        require(ref.findtext(".//{*}f") == formula, "图表引用范围不符")
        points = ref.findall(".//{*}pt")
        require(len(points) == len(expected), "图表数据点数不符")
        for i, (point, value) in enumerate(zip(points, expected, strict=True)):
            raw = point.findtext("{*}v")
            require(point.get("idx") == str(i) and raw == cells[f"{column}{i + 2}"], "图表缓存与工作簿不符")
            require((float(raw) if field == "val" else raw) == value, "图表与论文数据不符")
    return len(numbers)


def check_slide_tables(slides, paper):
    """Compare the numeric projections. Fixed method labels and screenshots are covered by FILES."""
    workload = paper["workload"]
    names = [row[0] for row in workload]
    require(list(slides) == list(range(4, 13)), "投影片表格位置不符")
    before, after = paper["behavior"][0], paper["behavior"][2]
    for actual, ref in zip(slides[4][1:], (before, after), strict=True):
        require([actual[1], actual[3]] == [ref[3], ref[6]] and actual[4].endswith(ref[8]), "病理前后对照不符")
    require(slides[7][1:] == [[*r[:3], f"{int(r[5]):,}", f"{int(r[6]):,}"] for r in workload], "调用总数不符")
    triggers = paper["triggers"]
    require(slides[8][0][3:] == names, "触发分组的队列顺序不符")
    for group, b3, a3, *counts in slides[8][1:]:
        rows = [t for t in triggers if t[1] in group.split("、")]
        require(rows and all(t[5:7] == [b3, a3] for t in rows), "每截点调用数不符")
        require(counts == [str(sum(int(r[2]) for r in rows if r[0] == name)) for name in names], "触发构成不符")
    require(slides[9][1:] == [[r[0], w[2], r[1], r[2]] for r, w in zip(paper["decisions"], workload, strict=True)],
            "门控配对不符")
    require([r[1:] for r in slides[10][1:]] == [r[1:3] for r in paper["sources"]], "缺件变化不符")
    require(slides[11][1:] == [[r[0], r[5] + " 天", r[7] + " 个截点"] for r in paper["recency"]], "判读间隔不符")
    require(slides[12][1:] == paper["pilot"], "历史先导表不符")


def check_deck(deck, handout, paper):
    pages = ET.fromstring(deck.read("ppt/presentation.xml")).find("{*}sldIdLst")
    require(len(pages) == 13, "页数不符")
    slides, sections, elapsed = {}, [], 0
    for i in range(1, len(pages) + 1):
        slide = ET.fromstring(deck.read(f"ppt/slides/slide{i}.xml"))
        title, = [text(s) for s in slide.findall(".//{*}sp") if s.find(".//{*}ph[@type='title']") is not None]
        if tables := native_tables(slide):
            slides[i], = tables
        notes = ET.fromstring(deck.read(f"ppt/notesSlides/notesSlide{i}.xml"))
        body, = [s for s in notes.findall(".//{*}sp") if s.find(".//{*}ph[@type='body']") is not None]
        lines = [text(p) for p in body.findall("{*}txBody/{*}p")]
        split = lines.index("Sources")
        require(lines[0] == "Notes" and split >= 4 and lines[split-2:split] == ["", ""] and any(lines[split+1:]),
                f"第 {i} 页备注结构不符")
        cues = "\n>\n".join("> " + line for line in lines[1:split-2])
        # Suggested timing comes from the handout. Slide titles and cues come from PowerPoint.
        start = f"{elapsed // 60}:{elapsed % 60:02d}"
        prefix = f"### {i:02d}　{start}–"
        times = re.findall("^" + re.escape(prefix) + r"(\d+):([0-5]\d)　", handout, re.M)
        require(len(times) == 1, f"第 {i} 页起止时间不符")
        minutes, seconds = times[0]
        end = int(minutes) * 60 + int(seconds)
        require(end > elapsed, f"第 {i} 页时长不符")
        elapsed = end
        sections.append(f"{prefix}{minutes}:{seconds}　{title}\n\n{cues}")

    expected = "## 逐页陈述\n\n" + "\n\n".join(sections) + "\n\n## 追问与证据"
    require(elapsed == 548 and expected in handout and handout.count("## 逐页陈述") == 1, "逐页讲稿与演示文稿不符")
    check_slide_tables(slides, paper)
    work, windows = paper["workload"], paper["windows"]
    points = check_chart(deck, 1, [r[0] for r in work], [1 - int(r[5]) / int(r[6]) for r in work], "0.0%")
    points += check_chart(deck, 2, [r[0] + " 天" for r in windows], [int(r[1]) for r in windows], "0")
    return {"slides": len(pages), "speech_seconds": elapsed, "slide_tables": len(slides), "chart_points": points}


def verify(docs):
    raw = {}
    for name, expected in FILES.items():
        path = docs / name
        require(path.is_file() and not path.is_symlink(), f"缺少常规文件 {name}")
        raw[name] = path.read_bytes()
        require(sha256(raw[name]).hexdigest() == expected, f"{name} 的 SHA-256 不符")

    with ZipFile(BytesIO(raw["MDT-G07-chapters.docx"])) as word:
        paper, cells = paper_tables((docs / "G07论文方法与开发结果.md").read_text(encoding="utf-8"), word)
    with ZipFile(BytesIO(raw["MDT-G07-defense.pptx"])) as deck:
        result = check_deck(deck, (docs / "G07答辩讲稿.md").read_text(encoding="utf-8"), paper)
    return {**result, "files_sha256": FILES, "tables_sha256": TABLES_SHA256,
            "word_tables": len(paper), "word_cells": cells, "source_data_recomputed": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线核对 G07 发行文件和讲稿，不读取临床原表或运行记录。")
    parser.add_argument("--json", action="store_true", help="输出核对范围和指纹")
    args = parser.parse_args(argv)
    try:
        result = verify(DOCS)
    except Mismatch as exc:
        parser.exit(2, f"材料核对失败，{exc}。\n")
    except Exception as exc:
        # Never print document contents, private paths or XML text on errors.
        parser.exit(2, f"材料读取失败（{type(exc).__name__}）。\n")
    if args.json:
        print(json.dumps(result, sort_keys=True, indent=2))
    else:
        print(f"已核对四个文件、{result['word_cells']} 个论文表格单元格、{result['slides']} 页陈述、"
              f"{result['slide_tables']} 张演示表及 {result['chart_points']} 个图表数据点。未复算原件。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
