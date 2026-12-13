"""Detekcja typu pliku oraz parsowanie zawartości JSON/YAML z delegacją do rejestru zasobów `REGISTRY`."""

import json
from pathlib import Path
from typing import Any

import yaml

from grafana_normalizer.config import MAX_FOLDER_OWNER_LENGTH, OWNER_FILE_NAME
from grafana_normalizer.models import FileKind, ParsedFile
from grafana_normalizer.resources import REGISTRY

SUPPORTED_EXTENSIONS = (".json", ".yaml", ".yml")
_YAML_LOADER: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_YAML_DUMPER: Any = getattr(yaml, "CSafeDumper", yaml.SafeDumper)


def load_yaml(stream: Any) -> Any:
    """Wczytuje dokument YAML przy użyciu szybkiego parsera C (libyaml) z fallbackiem do czystego Pythona."""
    return yaml.load(stream, Loader=_YAML_LOADER)


def dump_yaml(data: Any) -> str:
    """Serializuje obiekt do formatu YAML przy użyciu szybkiego dumpera C (libyaml) z fallbackiem do Pythona."""
    return yaml.dump(data, Dumper=_YAML_DUMPER, sort_keys=False, allow_unicode=True)


def detect_and_parse(file_path: Path) -> ParsedFile:
    """
    Wczytuje plik z dysku i rozpoznaje jego typ przy użyciu centralnego rejestru zasobów:
    - ignoruje pliki ukryte (zaczynające się od '.') oraz niebędące JSON/YAML (np. readme.md),
    - obsługuje deklaratywny plik właściciela folderu (`folder_owner.yaml`),
    - deleguje rozpoznawanie zasobów Grafany (surowych i kanonicznych) do `REGISTRY`.
    """
    file_ext = file_path.suffix.lower()
    if file_path.name.startswith(".") or file_ext not in SUPPORTED_EXTENSIONS:
        return ParsedFile(path=file_path, kind=FileKind.IGNORED)

    try:
        with file_path.open(encoding="utf-8") as file:
            data = json.load(file) if file_ext == ".json" else load_yaml(file)
    except (OSError, json.JSONDecodeError, yaml.YAMLError) as exc:
        return ParsedFile(path=file_path, kind=FileKind.INVALID, error=str(exc))

    if not isinstance(data, dict):
        return ParsedFile(
            path=file_path,
            kind=FileKind.INVALID,
            error="file content must be a JSON/YAML object (dictionary)",
        )

    # 0. Rozpoznanie deklaratywnego pliku właściciela folderu (`folder_owner.yaml` z polem `owner`)
    if file_path.name == OWNER_FILE_NAME:
        raw_owner = data.get("owner")
        if not isinstance(raw_owner, str) or not raw_owner.strip():
            return ParsedFile(
                path=file_path,
                kind=FileKind.INVALID,
                data=data,
                error="Must define a non-empty string field 'owner'",
            )
        owner_val = raw_owner.strip()
        if len(owner_val) > MAX_FOLDER_OWNER_LENGTH:
            return ParsedFile(
                path=file_path,
                kind=FileKind.INVALID,
                data=data,
                error=(
                    f"Field 'owner' value '{owner_val}' exceeds maximum length "
                    f"of {MAX_FOLDER_OWNER_LENGTH} characters (got {len(owner_val)})"
                ),
            )
        extra_keys = set(data.keys()) - {"owner"}
        if extra_keys:
            unknown_str = ", ".join(sorted(str(k) for k in extra_keys))
            return ParsedFile(
                path=file_path,
                kind=FileKind.INVALID,
                data=data,
                error=f"Unsupported field(s): {unknown_str} (only 'owner' is allowed)",
            )
        return ParsedFile(
            path=file_path,
            kind=FileKind.FOLDER_OWNER,
            data=data,
            title=owner_val,
        )

    detected = REGISTRY.detect_manifest(file_path, data, file_ext)
    if detected is not None:
        return detected

    return ParsedFile(
        path=file_path,
        kind=FileKind.INVALID,
        data=data,
        error="unrecognized Grafana resource structure",
    )
