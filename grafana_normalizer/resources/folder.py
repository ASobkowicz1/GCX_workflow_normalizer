"""Handler zasobu `Folder` (`folder.grafana.app/v1`)."""

from pathlib import Path
from typing import Any

from grafana_normalizer import transformer
from grafana_normalizer.models import FileKind, ParsedFile
from grafana_normalizer.resources.base import ResourceHandler, ResourceScope


class FolderHandler(ResourceHandler):
    """Obsługa manifestów folderów Grafany (`folder.yaml`)."""

    kind = "Folder"
    api_group = "folder.grafana.app"
    gcx_plural = "folders"
    uid_prefix = "f"
    scope = ResourceScope.FOLDER
    apply_priority = 10
    canonical_file_kind = FileKind.CANONICAL_FOLDER
    raw_file_kind = FileKind.CANONICAL_FOLDER

    def detect(
        self,
        file_path: Path,
        data: dict[str, Any],
        file_ext: str,
        has_server_fields: bool,
    ) -> ParsedFile | None:
        api_version = str(data.get("apiVersion", ""))
        if api_version.startswith(f"{self.api_group}/") and data.get("kind") == self.kind:
            raw_spec = data.get("spec")
            spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
            title = spec.get("title")
            return ParsedFile(
                path=file_path,
                kind=FileKind.CANONICAL_FOLDER,
                data=data,
                title=title if isinstance(title, str) else None,
                resource_kind=self.kind,
                is_raw=False,
            )
        return None

    def normalize(
        self,
        parsed: ParsedFile,
        resource_uid: str,
        folder_uid: str | None = None,
    ) -> dict[str, Any]:
        return transformer.build_folder_manifest(
            title=(parsed.title or "").strip(),
            folder_uid=resource_uid,
            parent_uid=folder_uid,
        )

    def canonicalize_spec(self, spec: dict[str, Any]) -> dict[str, Any]:
        return {
            "title": str(spec.get("title", "")).strip(),
        }
