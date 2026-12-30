"""Data contracts shared between the parser, the page builder and the bot."""
from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field


class Author(BaseModel):
    username: str = ""
    name: str = ""
    url: str = ""


class ParsedItem(BaseModel):
    """One saved post extracted from an Instagram export."""

    shortcode: str
    url: str
    author: Author = Field(default_factory=Author)
    caption: str = ""
    saved_at: date | None = None
    collections: list[str] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)

    def normalized_hashtags(self) -> list[str]:
        """Hashtags without '#' — both from caption and extracted from it."""
        seen: list[str] = []
        for tag in [*self.hashtags, *extract_hashtags(self.caption)]:
            value = tag.lstrip("#").strip().lower()
            if value and value not in seen:
                seen.append(value)
        return seen


def extract_hashtags(caption: str) -> list[str]:
    import re

    return re.findall(r"#([\w\u0400-\u04FF]+)", caption or "")


class ParsedArchive(BaseModel):
    """Result of unpacking one export zip."""

    meta: dict = Field(default_factory=dict)
    items: list[ParsedItem] = Field(default_factory=list)


class Category(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    name: str
    icon: str = "📌"
    color: str = "#5b5bd6"
    soft: str = "#ecebff"
    description: str = ""


class CollectionMeta(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str
    count: int = 0
    icon: str = "📁"
    description: str = ""


class PageItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str
    title: str
    type: str = "Сохранёнка"
    category: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    highlights: list[str] = Field(default_factory=list)
    sections: list[dict] = Field(default_factory=list)
    links: list[dict] = Field(default_factory=list)
    url: str
    shortcode: str
    saved_at: str = ""
    author: Author = Field(default_factory=Author)
    collections: list[str] = Field(default_factory=list)
    hashtags: list[list[str]] = Field(default_factory=list)
    caption: str = ""


class PageData(BaseModel):
    model_config = ConfigDict(extra="allow")
    meta: dict
    categories: list[Category]
    collections: list[CollectionMeta] = Field(default_factory=list)
    items: list[PageItem]
