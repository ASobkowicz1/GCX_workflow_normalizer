"""Rejestr modułowych handlerów zasobów Grafany (`Folder`, `Dashboard`, `AlertRule`, `RecordingRule` oraz rozszerzenia)."""

from grafana_normalizer.resources.alertrule import AlertRuleHandler
from grafana_normalizer.resources.base import (
    CandidateResource,
    ResourceHandler,
    ResourceRegistry,
    ResourceScope,
    has_server_metadata,
)
from grafana_normalizer.resources.dashboard import DashboardHandler
from grafana_normalizer.resources.folder import (
    FolderHandler,
    TeamDirectoryCache,
    extract_folder_owner_team_uid,
    resolve_team_uid_via_gcx,
)
from grafana_normalizer.resources.recordingrule import RecordingRuleHandler

REGISTRY = ResourceRegistry()
REGISTRY.register(FolderHandler())
REGISTRY.register(DashboardHandler())
REGISTRY.register(AlertRuleHandler())
REGISTRY.register(RecordingRuleHandler())

__all__ = [
    "REGISTRY",
    "AlertRuleHandler",
    "CandidateResource",
    "DashboardHandler",
    "FolderHandler",
    "RecordingRuleHandler",
    "ResourceHandler",
    "ResourceRegistry",
    "ResourceScope",
    "TeamDirectoryCache",
    "extract_folder_owner_team_uid",
    "has_server_metadata",
    "resolve_team_uid_via_gcx",
]
