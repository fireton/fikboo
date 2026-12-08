"""Versioned, self-contained semantic tree shared by future exporters."""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import base64
import hashlib
import json

from .errors import FikbooError


@dataclass
class Author:
    name: str
    source_url: str


@dataclass
class Note:
    id: str
    source_id: str
    number: int
    content: list[dict]


@dataclass
class Chapter:
    id: str
    source_url: str
    title: str
    content: list[dict]
    notes: list[Note] = field(default_factory=list)


@dataclass
class Book:
    id: str
    source_url: str
    title: str
    authors: list[Author]
    chapters: list[Chapter] = field(default_factory=list)
    assets: list[dict] = field(default_factory=list)
    cover_asset_id: str | None = None
    warnings: list[str] = field(default_factory=list)
    schema_version: str = "1.0"
    format: str = "fikboo.raw"
    retrieved_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())

    def to_json(self):
        validate(self)
        return json.dumps(asdict(self), ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    @classmethod
    def from_json(cls, source):
        """Load a standalone RAW document without accessing HTML or the network."""
        try:
            data = json.loads(source)
            if data.get('format') != 'fikboo.raw' or data.get('schema_version') != '1.0':
                raise FikbooError('Неподдерживаемый формат или версия RAW')
            data['authors'] = [Author(**author) for author in data['authors']]
            chapters = []
            for chapter in data['chapters']:
                chapter['notes'] = [Note(**note) for note in chapter['notes']]
                chapters.append(Chapter(**chapter))
            data['chapters'] = chapters
            book = cls(**data)
            validate(book)
            return book
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise FikbooError(f'Некорректный RAW JSON: {exc}') from exc


def walk(nodes):
    for node in nodes:
        yield node
        yield from walk(node.get("children", []))


def plain_text(nodes):
    """Recover source text without note bodies or visual reference numbers."""
    parts = []
    for node in nodes:
        kind = node["type"]
        if kind == "text":
            parts.append(node["text"])
        elif kind == "line_break":
            parts.append("\n")
        elif kind == "scene_break":
            parts.append("\n")
        elif kind != "note_ref":
            parts.append(plain_text(node.get("children", [])))
    return "".join(parts)


def validate(book):
    if book.format != 'fikboo.raw' or book.schema_version != '1.0':
        raise FikbooError('Неподдерживаемый формат или версия RAW')
    if not book.title or not book.authors or not book.chapters:
        raise FikbooError("Книга должна содержать название, авторов и главы")
    chapter_ids, note_ids, reference_ids, anchors = set(), set(), set(), set()
    next_number = 1
    links = []
    for chapter in book.chapters:
        context = f"Глава {chapter.id} ({chapter.title})"
        if chapter.id in chapter_ids:
            raise FikbooError(f"{context}: повтор главы")
        chapter_ids.add(chapter.id)
        if not plain_text(chapter.content).strip():
            raise FikbooError(f"{context}: пустой текст")
        notes = {n.id: n for n in chapter.notes}
        if len(notes) != len(chapter.notes):
            raise FikbooError(f"{context}: повтор ID примечания")
        used = set()
        for node in walk(chapter.content):
            if node["type"] == "note_ref":
                target = node["note_id"]
                if target not in notes:
                    raise FikbooError(f"{context}: нет примечания {target}")
                if node["id"] in reference_ids:
                    raise FikbooError(f"{context}: повтор ID указателя {node['id']}")
                reference_ids.add(node["id"])
                if target not in used:
                    if notes[target].number != next_number:
                        raise FikbooError(f"{context}: нарушена нумерация {target}")
                    next_number += 1
                used.add(target)
        if set(notes) != used:
            raise FikbooError(f"{context}: несвязанные примечания {sorted(set(notes) - used)}")
        for note in chapter.notes:
            if note.id in note_ids or not plain_text(note.content).strip():
                raise FikbooError(f"{context}: повтор или пустое примечание {note.id}")
            note_ids.add(note.id)
        for nodes in [chapter.content, *(n.content for n in chapter.notes)]:
            for node in walk(nodes):
                if node["type"] not in {
                    "text", "line_break", "paragraph", "emphasis", "strong", "link",
                    "note_ref", "scene_break", "heading", "blockquote", "anchor",
                    "underline", "strikethrough", "superscript", "subscript",
                }:
                    raise FikbooError(f"{context}: неизвестный узел {node['type']}")
                if node["type"] == "anchor":
                    if node["id"] in anchors:
                        raise FikbooError(f"{context}: конфликт якоря {node['id']}")
                    anchors.add(node["id"])
                if node["type"] == "link" and "target_id" in node:
                    links.append((context, node["target_id"]))
    for context, target in links:
        if target not in anchors:
            raise FikbooError(f"{context}: потеряна внутренняя ссылка {target}")
    assets = {a["id"]: a for a in book.assets}
    if len(assets) != len(book.assets):
        raise FikbooError("Конфликт ID ресурсов")
    if book.cover_asset_id and book.cover_asset_id not in assets:
        raise FikbooError("Обложка не встроена в JSON")
    for asset in book.assets:
        try:
            data = base64.b64decode(asset["data"], validate=True)
        except (ValueError, KeyError) as exc:
            raise FikbooError("Некорректный встроенный ресурс") from exc
        if asset.get("encoding") != "base64" or hashlib.sha256(data).hexdigest() != asset["sha256"]:
            raise FikbooError("Нарушена целостность встроенного ресурса")
