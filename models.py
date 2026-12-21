#!/usr/bin/env python3
from __future__ import annotations

from typing import Literal, Optional
from urllib.parse import quote_plus

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Settings(BaseModel):
    model_config = ConfigDict(extra="ignore")

    alert_cooldown_days: int = Field(default=7, ge=0)
    llm_model: str = "gemini-3.5-flash-lite"
    history_retention_days: int = Field(default=180, ge=1)


class SourceTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    url_template: str

    @field_validator("url_template")
    @classmethod
    def validate_template(cls, value: str) -> str:
        if "{query}" not in value:
            raise ValueError("url_template muss '{query}' enthalten")
        return value

    def build_url(self, query: str) -> str:
        return self.url_template.replace("{query}", quote_plus(query))


class CategoryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sources: list[str] = Field(default_factory=list)
    grocery_stores: list[str] = Field(default_factory=list)

    @field_validator("sources", "grocery_stores", mode="before")
    @classmethod
    def none_to_list(cls, value):
        return [] if value is None else value


class WatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str
    query: str
    category: str = "general"
    enabled: bool = True
    min_price: float = Field(default=0.0, ge=0)
    target_price: float = Field(gt=0)
    unit: Literal["piece", "kg", "l", "m"]
    include_keywords: list[str] = Field(default_factory=list)
    include_match_mode: Literal["all", "any"] = "all"
    exclude_keywords: list[str] = Field(default_factory=list)
    llm_hint: str = ""
    sources: Optional[list[str]] = None
    extra_urls: list[str] = Field(default_factory=list)
    grocery_stores: Optional[list[str]] = None
    search_query: str | None = None
    use_web_search: bool = False

    @field_validator("include_keywords", "exclude_keywords", "extra_urls", mode="before")
    @classmethod
    def none_to_list(cls, value):
        return [] if value is None else value

    @field_validator("sources", "grocery_stores", mode="before")
    @classmethod
    def keep_none_or_list(cls, value):
        # None = Kategorie-Default erben; explizite Liste = Override
        return None if value is None else value

    def effective_search_query(self) -> str:
        return self.search_query or self.query


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[2] = 2
    settings: Settings = Field(default_factory=Settings)
    sources: dict[str, SourceTemplate] = Field(default_factory=dict)
    categories: dict[str, CategoryConfig] = Field(default_factory=dict)
    watches: list[WatchItem] = Field(default_factory=list)

    def _category_key(self, category: str) -> str:
        return (category or "").strip().lower()

    def category_for(self, watch: WatchItem) -> CategoryConfig | None:
        key = self._category_key(watch.category)
        if key in self.categories:
            return self.categories[key]
        # case-insensitive fallback
        for k, v in self.categories.items():
            if k.strip().lower() == key:
                return v
        return None

    def resolve_sources(self, watch: WatchItem) -> list[str]:
        if watch.sources is not None:
            return list(watch.sources)
        cat = self.category_for(watch)
        return list(cat.sources) if cat else []

    def resolve_grocery_stores(self, watch: WatchItem) -> list[str]:
        if watch.grocery_stores is not None:
            return list(watch.grocery_stores)
        cat = self.category_for(watch)
        return list(cat.grocery_stores) if cat else []

    @model_validator(mode="after")
    def validate_config(self) -> "AppConfig":
        known = set(self.sources.keys())
        # Kategorien-Quellen validieren
        for cat_name, cat in self.categories.items():
            unknown = [key for key in cat.sources if key not in known]
            if unknown:
                raise ValueError(
                    f"Kategorie '{cat_name}' referenziert unbekannte sources: {unknown}. "
                    f"Bekannte sources: {sorted(known)}"
                )

        # Watch-Quellen validieren + Auflösung prüfen
        for watch in self.watches:
            resolved_sources = self.resolve_sources(watch)
            unknown = [key for key in resolved_sources if key not in known]
            if unknown:
                raise ValueError(
                    f"Watch '{watch.id}' referenziert unbekannte sources: {unknown}. "
                    f"Bekannte sources: {sorted(known)}"
                )
            if watch.enabled:
                resolved_grocery = self.resolve_grocery_stores(watch)
                if not resolved_sources and not resolved_grocery and not watch.extra_urls and not watch.use_web_search:
                    raise ValueError(
                        f"Aktiver Watch '{watch.id}' hat nach Auflösung keine Quelle "
                        f"(sources/grocery_stores/extra_urls/use_web_search)."
                    )
        return self

    def resolve_urls(self, watch: WatchItem) -> list[dict[str, str]]:
        """Gibt URL-Einträge als {"source_id": ..., "url": ...} zurück."""
        entries: list[dict[str, str]] = []
        seen: set[str] = set()
        search_query = watch.effective_search_query()
        for key in self.resolve_sources(watch):
            url = self.sources[key].build_url(search_query)
            if url not in seen:
                entries.append({"source_id": key, "url": url})
                seen.add(url)
        for url in watch.extra_urls:
            if url and url not in seen:
                entries.append({"source_id": "extra", "url": url})
                seen.add(url)
        return entries


class ExtractedOffer(BaseModel):
    shop: str = Field(description="Name des Schweizer Shops oder Händlers")
    product_name: str = Field(description="Vollständiger Produktname inkl. Packungsgrösse")
    price_chf: float = Field(description="Gesamtpreis in CHF als Zahl")
    quantity_value: float = Field(
        default=1.0,
        description="Gesamtmenge (z.B. 1.0 für 1 Stück, 4080 für 48x85g, 9.0 für 6x1.5L)",
    )
    quantity_unit: Literal["piece", "kg", "g", "l", "ml", "m", "cm", "mm"] = Field(
        default="piece",
        description="Einheit der extrahierten Menge",
    )
    url: str = Field(default="", description="Direktlink zum Angebot oder zur Suchseite")


class OfferList(BaseModel):
    offers: list[ExtractedOffer] = Field(default_factory=list)
