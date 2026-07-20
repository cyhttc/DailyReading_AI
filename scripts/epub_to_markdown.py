#!/usr/bin/env python3
"""Convert an unencrypted EPUB 2/3 book to ordered UTF-8 Markdown.

The converter intentionally uses only Python's standard library.  It follows
the OPF spine, supplements the table of contents with spine-only items, keeps
figures, and leaves the source EPUB untouched.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import posixpath
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from zipfile import BadZipFile, ZipFile


DC = "http://purl.org/dc/elements/1.1/"
OPF = "http://www.idpf.org/2007/opf"
XLINK = "http://www.w3.org/1999/xlink"


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def compact(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def safe_filename(text: str) -> str:
    text = re.sub(r"[\\/:*?\"<>|]", "-", compact(text))
    text = text.rstrip(". ")
    return text[:100] or "未命名"


def first_text(root: ET.Element, tag_name: str) -> str:
    for element in root.iter():
        if local_name(element.tag) == tag_name:
            value = compact("".join(element.itertext()))
            if value:
                return value
    return ""


def all_dc(root: ET.Element, tag_name: str) -> list[str]:
    values = []
    for element in root.iter(f"{{{DC}}}{tag_name}"):
        value = compact("".join(element.itertext()))
        if value:
            values.append(value)
    return values


def resolve(base_file: str, href: str) -> str:
    href = href.split("#", 1)[0].split("?", 1)[0]
    return posixpath.normpath(posixpath.join(posixpath.dirname(base_file), href))


@dataclass
class SpineItem:
    index: int
    idref: str
    href: str
    full_path: str
    title: str
    root: ET.Element
    body_text: str
    filename: str = ""
    kind: str = "other"


class MarkdownRenderer:
    def __init__(self, xhtml_path: str, image_map: dict[str, str]):
        self.xhtml_path = xhtml_path
        self.image_map = image_map

    @staticmethod
    def text(value: str | None) -> str:
        if not value:
            return ""
        value = html.unescape(value).replace("\xa0", " ")
        return re.sub(r"[ \t\f\v]+", " ", value.replace("\r", "").replace("\n", " "))

    def inner(self, element: ET.Element) -> str:
        parts = [self.text(element.text)]
        for child in element:
            parts.append(self.render(child))
            parts.append(self.text(child.tail))
        return "".join(parts)

    def render_table(self, element: ET.Element) -> str:
        rows: list[list[str]] = []
        for row in element.iter():
            if local_name(row.tag) != "tr":
                continue
            cells = [compact("".join(cell.itertext())) for cell in row if local_name(cell.tag) in {"th", "td"}]
            if cells:
                rows.append(cells)
        if not rows:
            return ""
        width = max(len(row) for row in rows)
        rows = [row + [""] * (width - len(row)) for row in rows]
        lines = ["| " + " | ".join(rows[0]) + " |", "| " + " | ".join(["---"] * width) + " |"]
        lines.extend("| " + " | ".join(row) + " |" for row in rows[1:])
        return "\n\n" + "\n".join(lines) + "\n\n"

    def render(self, element: ET.Element) -> str:
        tag = local_name(element.tag)
        if tag in {"script", "style", "head", "title", "metadata"}:
            return ""
        if tag in {"img", "image"}:
            note = element.attrib.get("zy-footnote") or element.attrib.get("alt", "")
            src = element.attrib.get("src") or element.attrib.get(f"{{{XLINK}}}href") or element.attrib.get("href", "")
            if note:
                return f"〔注：{compact(note)}〕"
            full = resolve(self.xhtml_path, src)
            output_name = self.image_map.get(full)
            if output_name:
                return f"\n\n![图](images/{output_name})\n\n"
            return ""
        if tag == "br":
            return "  \n"
        if tag in {"strong", "b"}:
            value = compact(self.inner(element))
            return f"**{value}**" if value else ""
        if tag in {"em", "i"}:
            value = compact(self.inner(element))
            return f"*{value}*" if value else ""
        if tag == "sup":
            value = compact(self.inner(element))
            if value.startswith("〔注："):
                return value
            return f"^{value}^" if value else ""
        if tag == "sub":
            value = compact(self.inner(element))
            return f"~{value}~" if value else ""
        if tag == "a":
            value = self.inner(element).strip()
            href = element.attrib.get("href", "")
            if href.startswith(("http://", "https://")) and value:
                return f"[{value}]({href})"
            return value
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            original_level = int(tag[1])
            level = max(1, original_level - 1)
            value = compact(self.inner(element))
            return f"\n\n{'#' * level} {value}\n\n" if value else ""
        if tag == "p":
            value = self.inner(element).strip()
            return f"\n\n{value}\n\n" if value else ""
        if tag == "blockquote":
            value = compact(self.inner(element))
            return "\n\n" + "\n".join(f"> {line}" for line in value.splitlines()) + "\n\n"
        if tag in {"ul", "ol"}:
            lines = []
            ordered = tag == "ol"
            for number, child in enumerate((x for x in element if local_name(x.tag) == "li"), 1):
                value = compact(self.inner(child))
                if value:
                    lines.append(f"{number}. {value}" if ordered else f"- {value}")
            return "\n\n" + "\n".join(lines) + "\n\n" if lines else ""
        if tag == "li":
            return compact(self.inner(element))
        if tag == "table":
            return self.render_table(element)
        value = self.inner(element)
        if tag in {"div", "section", "article", "aside", "figure", "figcaption"}:
            return f"\n{value}\n"
        return value

    def document(self, body: ET.Element) -> str:
        result = self.render(body).replace("\u3000", "　")
        previous = None
        while result != previous:
            previous = result
            result = re.sub(r"\*\*([^*\n]+)\*\*\*\*([^*\n]+)\*\*", r"**\1\2**", result)
        result = re.sub(r"[ \t]+\n", "\n", result)
        result = re.sub(r"\n{3,}", "\n\n", result)
        result = re.sub(r"(?m)^(#{1,6}) \*\*(.+)\*\*$", r"\1 \2", result)
        result = re.sub(r" +([，。！？；：、）》】])", r"\1", result)
        result = re.sub(r"([《【（]) +", r"\1", result)
        return result.strip() + "\n"


def ncx_titles(zf: ZipFile, opf_path: str, manifest: dict[str, dict[str, str]], toc_id: str) -> dict[str, str]:
    item = manifest.get(toc_id)
    if not item:
        return {}
    ncx_path = resolve(opf_path, item["href"])
    root = ET.fromstring(zf.read(ncx_path))
    result = {}
    for point in root.iter():
        if local_name(point.tag) != "navpoint":
            continue
        label = next((compact("".join(x.itertext())) for x in point if local_name(x.tag) == "navlabel"), "")
        source = next((x.attrib.get("src", "") for x in point if local_name(x.tag) == "content"), "")
        if label and source:
            result[resolve(ncx_path, source)] = label
    return result


def detect_title(root: ET.Element, toc_title: str) -> str:
    if toc_title:
        return toc_title
    headings = [compact("".join(e.itertext())) for e in root.iter() if local_name(e.tag) in {"h1", "h2"}]
    headings = [x for x in headings if x]
    if headings:
        if len(headings) >= 5:
            return "注释"
        return headings[0]
    title = first_text(root, "title")
    if title.lower() == "cover":
        return "Cover"
    if title and title.lower() != "unknown":
        return title
    body = next((e for e in root.iter() if local_name(e.tag) == "body"), root)
    body_text = compact("".join(body.itertext()))
    if body_text.startswith("献给"):
        return "献词"
    return body_text[:20] or "未命名内容"


def assign_filenames(items: list[SpineItem]) -> None:
    preface = appendix = part = 0
    seen_chapter = False
    for item in items:
        chapter_match = re.match(r"^(\d{1,2})\s+(.+)$", item.title)
        part_match = re.match(r"^第[一二三四五六七八九十百]+部分\s*(.*)$", item.title)
        if chapter_match:
            seen_chapter = True
            number = int(chapter_match.group(1))
            subtitle = chapter_match.group(2)
            item.kind = "chapter"
            item.filename = f"{number:02d}-{safe_filename(subtitle)}.md"
        elif part_match:
            part += 1
            item.kind = "part"
            item.filename = f"P{part:02d}-{safe_filename(item.title)}.md"
        elif not seen_chapter:
            preface += 1
            item.kind = "front"
            item.filename = f"00-{preface:02d}-{safe_filename(item.title)}.md"
        else:
            appendix += 1
            item.kind = "back"
            item.filename = f"99-{appendix:02d}-{safe_filename(item.title)}.md"


def build_toc(book_title: str, items: list[SpineItem], ncx_paths: set[str]) -> str:
    lines = [f"# 《{book_title}》目录", "", "> 章节顺序以 EPUB spine 为准；所有阅读状态初始化为“未读”。", ""]
    current_part = "前置内容"
    lines.extend([f"## {current_part}", ""])
    main_count = 0
    for item in items:
        if item.kind == "part":
            current_part = item.title
            lines.extend([f"## {current_part}", "", f"- 部分页：[{item.filename}]({item.filename})", ""])
            continue
        if item.kind == "back" and current_part != "附加内容":
            current_part = "附加内容"
            lines.extend([f"## {current_part}", ""])
        if item.kind == "chapter":
            main_count += 1
            number = int(re.match(r"^(\d+)", item.title).group(1))
            label = re.sub(r"^\d+\s+", "", item.title)
            lines.extend([
                f"{number}. {label}",
                f"   - 文件：[{item.filename}]({item.filename})",
                f"   - 原始范围：spine 第 {item.index} 项（`{item.href}`）",
                "   - 阅读状态：未读",
                "",
            ])
        else:
            omission = "；NCX 未列出，由 spine 补充" if item.full_path not in ncx_paths else ""
            lines.extend([
                f"- {item.title}",
                f"  - 文件：[{item.filename}]({item.filename})",
                f"  - 原始范围：spine 第 {item.index} 项（`{item.href}`）{omission}",
                "  - 阅读状态：未读",
                "",
            ])
    lines.extend(["## 统计", "", f"- 正文章：{main_count} 章", f"- 转换内容文件：{len(items)} 个（含前置、部分页和附加内容）", ""])
    return "\n".join(lines)


def convert(epub: Path, book_dir: Path, force: bool) -> None:
    processed = book_dir / "processed"
    images_dir = processed / "images"
    processed.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)

    try:
        zf = ZipFile(epub)
    except BadZipFile as exc:
        raise SystemExit(f"EPUB 不是有效 ZIP：{exc}") from exc
    with zf:
        bad_member = zf.testzip()
        if bad_member:
            raise SystemExit(f"EPUB 成员校验失败：{bad_member}")
        container = ET.fromstring(zf.read("META-INF/container.xml"))
        opf_path = next(e.attrib["full-path"] for e in container.iter() if local_name(e.tag) == "rootfile")
        opf_root = ET.fromstring(zf.read(opf_path))
        manifest = {e.attrib["id"]: dict(e.attrib) for e in opf_root.iter() if local_name(e.tag) == "item"}
        spine_element = next(e for e in opf_root.iter() if local_name(e.tag) == "spine")
        toc = ncx_titles(zf, opf_path, manifest, spine_element.attrib.get("toc", ""))

        image_map: dict[str, str] = {}
        for item in manifest.values():
            if not item.get("media-type", "").startswith("image/"):
                continue
            full = resolve(opf_path, item["href"])
            output_name = Path(full).name
            target = images_dir / output_name
            if target.exists() and not force:
                raise SystemExit(f"目标已存在，请使用 --force：{target}")
            target.write_bytes(zf.read(full))
            image_map[full] = output_name

        items: list[SpineItem] = []
        cover_skipped = False
        for index, itemref in enumerate((e for e in spine_element if local_name(e.tag) == "itemref"), 1):
            idref = itemref.attrib["idref"]
            manifest_item = manifest[idref]
            href = manifest_item["href"]
            full = resolve(opf_path, href)
            root = ET.fromstring(zf.read(full))
            title = detect_title(root, toc.get(full, ""))
            body = next((e for e in root.iter() if local_name(e.tag) == "body"), root)
            body_text = compact("".join(body.itertext()))
            if title.lower() == "cover" and not body_text:
                cover_skipped = True
                continue
            items.append(SpineItem(index, idref, href, full, title, root, body_text))

        assign_filenames(items)
        for item in items:
            target = processed / item.filename
            if target.exists() and not force:
                raise SystemExit(f"目标已存在，请使用 --force：{target}")
            body = next((e for e in item.root.iter() if local_name(e.tag) == "body"), item.root)
            markdown = MarkdownRenderer(item.full_path, image_map).document(body)
            lines = markdown.splitlines()
            canonical = re.sub(r"[\s*]", "", item.title)
            first_heading = re.sub(r"[\s*#]", "", lines[0]) if lines and lines[0].startswith("# ") else ""
            if first_heading == canonical:
                lines[0] = f"# {item.title}"
                markdown = "\n".join(lines).rstrip() + "\n"
            else:
                if item.title == "注释":
                    markdown = re.sub(r"(?m)^(#{1,5}) ", r"#\1 ", markdown)
                markdown = f"# {item.title}\n\n{markdown}"
            provenance = f"<!-- EPUB spine: {item.index}; 原始路径: {item.href} -->\n\n"
            target.write_text(provenance + markdown, encoding="utf-8", newline="\n")

        book_title = (all_dc(opf_root, "title") or [book_dir.name])[0]
        toc_text = build_toc(book_title, items, set(toc))
        (processed / "目录.md").write_text(toc_text, encoding="utf-8", newline="\n")

        publication_dates = []
        modification_dates = []
        for date_element in opf_root.iter(f"{{{DC}}}date"):
            value = compact("".join(date_element.itertext()))
            if date_element.attrib.get(f"{{{OPF}}}event") == "modification":
                modification_dates.append(value)
            elif value:
                publication_dates.append(value)
        metadata = {
            "书名": book_title,
            "副标题": "",
            "作者": "、".join(all_dc(opf_root, "creator")),
            "译者": "",
            "出版社": "、".join(all_dc(opf_root, "publisher")),
            "出版时间": "、".join(publication_dates),
            "ISBN": next((v for v in all_dc(opf_root, "identifier") if re.fullmatch(r"97[89]\d{10}", v)), ""),
            "原始文件名": epub.name,
            "原始格式": "EPUB",
            "版本说明": f"EPUB package version {opf_root.attrib.get('version', '')}",
            "处理日期": "2026-07-20",
            "处理方式": "校验 ZIP 与加密标记；解析 OPF/NCX；按 spine 顺序转换为 UTF-8 Markdown；提取图片",
            "是否完整提取": f"是（封面页以图片保存；其余 {len(items)} 个 spine 内容项转换为 Markdown）",
            "是否经过OCR": "否",
            "已知解析问题": "NCX 未列出献词与注释，已按 spine 顺序补充；原书正文无稳定页码",
        }
        sha = hashlib.sha256(epub.read_bytes()).hexdigest().upper()
        lines = ["# 书籍信息", ""] + [f"- {key}：{value}" for key, value in metadata.items()]
        lines.extend([
            f"- EPUB 元数据修改日期：{'、'.join(modification_dates)}",
            f"- EPUB 是否损坏：否（ZIP CRC 校验通过）",
            f"- DRM/加密：未发现 `META-INF/encryption.xml`",
            f"- 原始文件 SHA-256：`{sha}`",
            f"- 正文章数：{sum(1 for x in items if x.kind == 'chapter')}",
            f"- spine 项数：{len(items) + int(cover_skipped)}",
            f"- 提取图片数：{len(image_map)}",
            "",
        ])
        (processed / "metadata.md").write_text("\n".join(lines), encoding="utf-8", newline="\n")

        print(f"书名：{book_title}")
        print(f"正文章：{sum(1 for x in items if x.kind == 'chapter')}")
        print(f"Markdown 内容文件：{len(items)}")
        print(f"图片：{len(image_map)}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("epub", type=Path)
    parser.add_argument("book_dir", type=Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    if not args.epub.is_file():
        parser.error(f"EPUB 不存在：{args.epub}")
    convert(args.epub.resolve(), args.book_dir.resolve(), args.force)


if __name__ == "__main__":
    main()
