"""Funkcje odpowiedzialne za kanonizację ścieżek, wyliczanie głębokości drzewa, generowanie UID i nazw plików."""

import hashlib
import re
import unicodedata
from pathlib import Path

MANAGED_UID_PATTERN = re.compile(r"^(f|d|a|r)-[0-9a-f]{20}$")
POLISH_TRANSLATION_TABLE = str.maketrans(
    {
        "ą": "a",
        "ć": "c",
        "ę": "e",
        "ł": "l",
        "ń": "n",
        "ó": "o",
        "ś": "s",
        "ź": "z",
        "ż": "z",
        "Ą": "a",
        "Ć": "c",
        "Ę": "e",
        "Ł": "l",
        "Ń": "n",
        "Ó": "o",
        "Ś": "s",
        "Ź": "z",
        "Ż": "z",
    }
)
SLUG_CLEANUP_RE = re.compile(r"[^a-z0-9]+")


def is_managed_uid(name: str) -> bool:
    """
    Sprawdza, czy UID zasobu pasuje do deterministycznego formatu któregoś z zarejestrowanych zasobów
    (np. `^(f|d|a|r)-...` oraz dowolnych prefiksów z `REGISTRY`).
    Zasoby stworzone ręcznie w UI Grafany mają inny format UID, więc są w 100% chronione przed usunięciem.
    """
    from grafana_normalizer.resources import REGISTRY

    return REGISTRY.is_managed_uid(name)


def get_canonical_folder_path(root_path: Path, target_path: Path) -> str | None:
    """
    Wyznacza kanoniczną ścieżkę folderu Grafany względem katalogu głównego `data/`.
    Zwraca None dla samego katalogu głównego, plików leżących bezpośrednio w `data/`
    oraz ścieżek znajdujących się poza `data/`.
    """
    root_path = root_path.resolve()
    target_path = target_path.resolve()
    if root_path == target_path or not root_path.exists():
        return None

    # Rozpoznajemy czy target_path wskazuje na plik (również gdy plik został już usunięty w git diff)
    known_file_extensions = {".json", ".yaml", ".yml", ".md", ".txt", ".prom", ".tf"}
    is_file = target_path.is_file() if target_path.exists() else target_path.suffix.lower() in known_file_extensions

    folder_path = target_path.parent if is_file else target_path
    if folder_path == root_path or not folder_path.is_relative_to(root_path):
        return None

    rel_folder = folder_path.relative_to(root_path)
    if any(part.startswith(".") for part in rel_folder.parts):
        return None

    # Normalizacja separatorów do '/' oraz kodowania znaków Unicode do standardu NFC
    relative_path = rel_folder.as_posix()
    relative_path_normalized = unicodedata.normalize("NFC", relative_path)
    return relative_path_normalized


def get_folder_depth(canonical_folder_path: str | None) -> int:
    """Zwraca poziom zagnieżdżenia folderu w Grafanie (1 = folder główny, max 4 podfoldery w Grafanie)."""
    if not canonical_folder_path:
        return 0
    return canonical_folder_path.count("/") + 1


def generate_uid(prefix: str, canonical_folder_path: str | None, title: str | None = None) -> str:
    """
    Generuje deterministyczny, 22-znakowy identyfikator UID zasobu (np. f-<20_hex>, d-<20_hex>, a-<20_hex>, r-<20_hex>)
    na podstawie kanonicznej ścieżki folderu oraz (opcjonalnie) tytułu zasobu.
    """
    if not canonical_folder_path:
        raise ValueError("canonical_folder_path cannot be empty")
    identity = f"{canonical_folder_path}::{title.strip()}" if title else canonical_folder_path
    normalized_identity = unicodedata.normalize("NFC", identity)
    hashed_identity = hashlib.sha256(normalized_identity.encode("utf-8")).hexdigest()[:20]
    return f"{prefix}-{hashed_identity}"


def slugify_token(text: str) -> str:
    """Przekształca dowolny tekst (np. nazwę folderu lub tytuł) w bezpieczny token ASCII (małe litery, słowa oddzielone '-')."""
    lowered = text.lower().translate(POLISH_TRANSLATION_TABLE)
    normalized = (
        unicodedata.normalize("NFKD", lowered)
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return SLUG_CLEANUP_RE.sub("-", normalized).strip("-")


def slugify_filename(
    title: str,
    suffix: str = ".yaml",
    prefix: str | None = None,
) -> str:
    """
    Przekształca tytuł zasobu na bezpieczną nazwę pliku (małe litery, bez polskich znaków, słowa oddzielone '-').
    Jeśli podano `prefix` (np. 'd' dla dashboardu lub 'a' dla alertu), dodaje go na początku: `d-<slug>.yaml`.
    """
    slug = slugify_token(title)
    if not slug:
        raise ValueError(f"cannot generate valid filename slug from title: {title!r}")
    if prefix:
        return f"{prefix}-{slug}{suffix}"
    return f"{slug}{suffix}"
