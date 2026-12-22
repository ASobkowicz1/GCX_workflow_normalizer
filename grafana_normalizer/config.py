"""Centralna konfiguracja domyślnych ścieżek, limitów walidacji oraz docelowych wersji API Grafany."""

# Domyślne katalogi zasobów w repozytorium (możliwe do nadpisania flagami CLI --data-dir oraz --operations-dir)
DEFAULT_DATA_DIR = "grafana"
DEFAULT_OPERATIONS_DIR = "operations"

# Domyślna ścieżka/nazwa binarki Grafana CLI (możliwa do nadpisania flagą --gcx-bin)
DEFAULT_GCX_BIN = "./gcx"

# Maksymalna głębokość katalogów względem `grafana/`:
# 1 poziom folderu głównego (L0) + maks. 4 poziomy zagnieżdżeń podfolderów w Grafanie (L1..L4) = 5
MAX_GRAFANA_FOLDER_DEPTH = 5

# Zastrzeżone nazwy plików metadanych folderu
FOLDER_MANIFEST_NAME = "folder.yaml"
OWNER_FILE_NAME = "folder_owner.yaml"

# Maksymalna dozwolona długość kodu/nazwy zespołu w `folder_owner.yaml` (pole `owner`)
MAX_FOLDER_OWNER_LENGTH = 6

# Globalne wykluczenia folderów dla wszystkich wtyczek walidujących (np. ("**/Sandbox", "Infrastructure/Lab"))
VALIDATING_EXCLUDE_FOLDERS: tuple[str, ...] = ()

# Wzorce hostów Grafany Cloud zamieniane na ścieżki względne w linkach dashboardów (np. ("*.grafana.net",))
GRAFANA_LINK_HOSTS: tuple[str, ...] = ("*.grafana.net",)

# Docelowe (kanoniczne) wersje API Kubernetes w Grafanie Cloud
CANONICAL_FOLDER_API_VERSION = "folder.grafana.app/v1"
CANONICAL_DASHBOARD_V1_API_VERSION = "dashboard.grafana.app/v1"
CANONICAL_DASHBOARD_V2_API_VERSION = "dashboard.grafana.app/v2"
CANONICAL_ALERT_API_VERSION = "rules.alerting.grafana.app/v1beta1"
CANONICAL_IAM_API_VERSION = "iam.grafana.app/v0alpha1"
