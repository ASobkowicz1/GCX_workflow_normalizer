# Grafana Observability as Code (GCX GitOps Engine)

Produkcyjny, zunifikowany silnik GitOps w Pythonie (`grafana_normalizer`) do zarządzania zasobami Grafany Cloud (**Foldery wielopoziomowe**: folder główny + maks. 4 poziomy podfolderów, **Dashboardy**, **Alert Rules**, **Recording Rules** oraz opcjonalne zasoby globalne w `operations/`) przy użyciu oficjalnego narzędzia **Grafana CLI (`gcx`)** i **GitHub Actions**.

---

## 🎯 Architektura

1. **Jedno narzędzie — 3 tryby porównania na wspólnym rdzeniu (`grafana_normalizer`):**
   - **Domyślny tryb Git Diff (PR & Deploy po Merge):** przetwarza i wdraża wyłącznie deltę dotkniętą w PR lub commicie (minimalny *blast radius*, czas wdrożenia 2–3 s).
   - **Tryb `--live` (Audyt i naprawa dryfu):** porównuje stan repozytorium 1:1 ze stanem pobranym z żywego API Grafany (`gcx resources pull`), wykrywa ręczne zmiany (*drift*) i odtwarza/czyści wyłącznie zasoby zarządzane z repozytorium (100% ochrony ręcznych zasobów w UI dzięki deterministycznym prefiksom UID).
   - **Tryb `--skip-diff` (Pełny skan dysku):** pozwala na normalizację + walidację offline wszystkich plików w ścieżce (również poza Gitem) albo pełny bootstrap / Disaster Recovery push bez usuwania zasobów.
2. **Żelazna zasada UID i odporność na błędy:**
   - **Deterministyczny UID z pełnej ścieżki:** UID każdego zasobu (`f-...`, `d-...`, `a-...`, `r-...` lub prefiks rozszerzenia) jest **zawsze** wyliczane z pełnej ścieżki kanonicznej i tytułu (brak zewnętrznego pliku stanu, zero wyjątków i zero konfliktów po copy-paste).
   - **Dwufazowy, atomowy zapis dyskowy (`reconciler`):** najpierw walidowana i przygotowywana jest cała struktura w pamięci (w tym wtyczki `mutating/` i rozwiązywanie `folder_owner.yaml`). Jeśli w którymkolwiek katalogu wystąpi błąd `ERROR`, silnik **nie zapisuje ani nie usuwa żadnego pliku na dysku**, a pojedyncze zapisy YAML odbywają się atomowo przez plik tymczasowy (`replace`).
   - **Bezpieczna auto-diagnostyka paczek `gcx` i odporność `404`:** gdy skonsolidowany `gcx resources validate` lub `push` zawiedzie, silnik automatycznie bada pliki pojedynczo i raportuje wszystkie odrzucone zasoby naraz — dla zasobów wspierających serwerowy dry-run (`Folder`, `Dashboard`, `supports_server_dry_run = True`) używa bezinwazyjnego `validate` zamiast ponownego `push`. Przy usuwaniu zasobów ignoruje już skasowane ręcznie obiekty (`404 Not Found`).
   - **Odporna na szum kanonizacja dryfu (`--live`):** `canonicalize_spec` odfiltrowuje domyślne pola dopisywane przez backend Go Grafany (m.in. `schemaVersion`, wbudowaną adnotację `Annotations & Alerts`, puste `tags`/`links`/`templating`, domyślne `editable`/`graphTooltip`, formatowanie czasu `1m` vs `60s`), eliminując fałszywe zmiany `~ UPDATE`.
3. **Bezobsługowe flow dla programisty (PR & Squash Merge):**
   - Programista wrzuca surowy JSON/YAML (oraz opcjonalny `folder_owner.yaml`) i otwiera PR.
   - CI normalizuje manifesty, uruchamia wtyczki (`mutating/` $\rightarrow$ `validating/`), publikuje bot-commit ze statusem `success` i wkleja plan w stylu Terraform do komentarza PR.

---

## 📂 Struktura katalogów

```text
├── grafana/                            # Zasoby folderowe Grafany (1 katalog = 1 Folder w UI)
│   ├── Applications/
│   │   ├── folder.yaml
│   │   └── Checkout/
│   │       ├── folder.yaml
│   │       ├── folder_owner.yaml       # Opcjonalny właściciel folderu (`owner: L5A2`, maks. 6 znaków)
│   │       ├── d-checkout-api.yaml
│   │       ├── a-error-rate.yaml
│   │       └── r-request-rate.yaml
│   └── Infrastructure/
│       └── Azure/
│           ├── folder.yaml
│           └── d-vm-usage.yaml
├── operations/                         # Opcjonalny katalog zasobów globalnych stacka (np. contactpoints/, timeintervals/)
├── grafana_normalizer/                 # Zunifikowany pakiet GitOps (Git diff + --live + --skip-diff)
│   ├── config.py                       # Centralna konfiguracja domyślnych katalogów, limitów i wersji API Grafany
│   ├── cli.py                          # CLI: plan / deploy; --live, --skip-diff, --env, --operations-dir, --plugins-dir
│   ├── live_state.py                   # Pobieranie żywego stanu Grafany (`gcx resources pull`) dla `--live`
│   ├── planner.py                      # Planer Git diff, pełnego skanu dysku i stanu żywego (`--live`) + komendy GCX
│   ├── reconciler.py                   # Dwufazowa atomowa normalizacja `grafana/` (`FOLDER`) i `operations/` (`GLOBAL`)
│   ├── transformer.py                  # Transformacje do kanonicznych manifestów API Grafany (v1 / v2 / v1beta1 / IAM)
│   ├── parser.py                       # Szybkie parsowanie JSON/YAML (CSafeLoader / CSafeDumper) z delegacją do REGISTRY
│   ├── paths.py                        # Kanonizacja ścieżek, slugi i deterministyczne UID z pełnej ścieżki
│   ├── models.py                       # Dataklasy i wyliczenia (`StrEnum`)
│   ├── resources/                      # Modułowy rejestr handlerów zasobów (`ResourceHandler`, `REGISTRY`)
│   │   ├── base.py                     # Kontrakt `ResourceHandler`, `ResourceScope` (FOLDER/GLOBAL), `ResourceRegistry`
│   │   ├── folder.py                   # Handler `Folder` + sidecar `folder_owner.yaml` i zbiorczy cache zespołów API Grafany
│   │   ├── dashboard.py                # Handler `Dashboard`
│   │   ├── alertrule.py                # Handler `AlertRule`
│   │   └── recordingrule.py            # Handler `RecordingRule`
│   └── plugins/                        # Wtyczki CI (`mutating/` -> `validating/`) z deklaratywnymi nagłówkami
│       ├── loader.py                   # Loader, deklaratywne filtry (`KINDS`, `ENVS`, `EXCLUDE_FOLDERS`, `SEVERITY`) i inspekcja CLI
│       ├── mutating/                   # 01_dashboard_folder_tags.py, 02_strip_alert_panel_links.py, 03_alertrule_folder_labels.py, 04_relative_grafana_links.py, 05_unpause_alertrules.py
│       └── validating/                 # 01_validate_dashboard_links.py, _example_alertrule_quality.py
├── tests/                              # Zestaw testów jednostkowych i integracyjnych (`pytest`)
└── pyproject.toml                      # Konfiguracja projektu, zależności oraz narzędzi (`pytest`, `ruff`, `pyright`)
```

---

## 🚀 Użycie lokalne i w CI

### Wymagania
- Python $\ge$ 3.11
- Zależności zainstalowane przez `uv sync` (lub `pip install pyyaml pytest ruff pyright`)
- Binarka `gcx` (opcjonalnie przy pracy offline z `--skip-gcx`)

Domyślne wartości pochodzą z [`grafana_normalizer/config.py`](grafana_normalizer/config.py): `--repo-root .`, `--data-dir grafana`, `--operations-dir operations` oraz `--gcx-bin ./gcx`.

### Przegląd flag CLI

| Argument / Flaga | Domyślnie | Opis |
| :--- | :--- | :--- |
| `mode` (`plan` \| `deploy` \| `plugins`) | *(wymagany)* | `plan`: normalizacja + wtyczki + walidacja; `deploy`: wdrożenie zmian (`push` / `delete`); `plugins`: podgląd aktywnych wtyczek |
| `--repo-root` | `.` | Katalog główny repozytorium (lub nadrzędny katalog roboczy przy `--skip-diff`) |
| `--data-dir` | `grafana` | Podkatalog zasobów folderowych (`ResourceScope.FOLDER`) |
| `--operations-dir` | `operations` | Podkatalog zasobów globalnych (`ResourceScope.GLOBAL`) |
| `--base-ref` | `HEAD` | Bazowy ref Gita dla porównania delta (tylko domyślny tryb Git diff) |
| `--target-ref` | `None` (`HEAD` w `deploy`) | Docelowy ref Gita dla wdrożenia po merge (tylko tryb Git diff) |
| `--live` | `False` | Porównanie 1:1 dysku z żywym API Grafany (`gcx resources pull`); wyklucza się z `--skip-diff` i `--skip-gcx` |
| `--skip-diff` | `False` | Pełny skan wszystkich plików na dysku bez Gita; wyklucza się z `--live` |
| `--env` | `$GRAFANA_ENV` | Docelowy stack dla filtrów `ENVS`/`EXCLUDE_ENVS`, mapy `SEVERITY` oraz `ctx.env` |
| `--folder` | `None` | Filtr ścieżki folderu dla trybu `plugins` (np. `Applications/Checkout` lub `grafana/Applications/Sandbox`) |
| `--kind` | `None` | Filtr typu zasobu dla trybu `plugins` (np. `AlertRule`, `Dashboard`, `Folder`) |
| `--plugins-dir` | `grafana_normalizer/plugins` | Niestandardowy katalog wtyczek (`mutating/` i `validating/`) |
| `--no-plugins` | `False` | Wyłącza wszystkie wtyczki `mutating/` i `validating/` |
| `--gcx-bin` | `./gcx` | Ścieżka lub nazwa binarki Grafana CLI (`gcx`) |
| `--skip-gcx` | `False` | Tryb offline — całkowicie pomija wywołania `gcx` (wyklucza się z `--live`) |
| `--summary-file` | `None` | Zapisuje raport planu w Markdown do pliku (dodatkowo dopisywany do `$GITHUB_STEP_SUMMARY`) |

### 1. Tryb Git Diff (jedyny używający `--base-ref` / `--target-ref`)
- **PR (`plan` — normalizacja + wtyczki + walidacja delty):**
```bash
python3 -m grafana_normalizer plan --base-ref origin/prd --env prd --gcx-bin gcx
```
- **Po Merge (`deploy` — wdrożenie delty między commitami):**
```bash
python3 -m grafana_normalizer deploy --base-ref HEAD~1 --target-ref HEAD --gcx-bin gcx
```

### 2. Tryb `--live` (porównanie 1:1 dysk $\leftrightarrow$ żywa Grafana, bez Gita)
Nie wymaga `--base-ref` ani `--target-ref`:
- **Audyt dryfu (`plan --live` — czysty raport read-only bez `validate`/`push`/`delete`):**
```bash
python3 -m grafana_normalizer plan --live --env prd --gcx-bin gcx --summary-file plan.md
```
- **Naprawa dryfu (`deploy --live`):**
```bash
python3 -m grafana_normalizer deploy --live --env prd --gcx-bin gcx --summary-file plan.md
```

### 3. Tryb `--skip-diff` (pełny skan dysku, bez Gita)
Nie wymaga `--base-ref`, `--target-ref` ani repozytorium Git (działa także na luźnym folderze):
- **Pełna normalizacja i walidacja offline wszystkich zasobów:**
```bash
python3 -m grafana_normalizer plan --data-dir /sciezka/do/folderu --env prd --skip-diff --skip-gcx
```
- **Pełny push 100% zasobów z dysku (bootstrap / DR, nic nie usuwa):**
```bash
python3 -m grafana_normalizer deploy --skip-diff --gcx-bin gcx
```

### 4. Inspekcja efektywnych wtyczek (`plugins`)
Pokazuje dokładnie, które wtyczki `mutating/` i `validating/` uruchomią się dla danego stacka, folderu lub typu zasobu — wraz z efektywnym `SEVERITY` oraz powodem pominięcia pozostałych wtyczek:
- **Efektywne wtyczki dla stacka `prd`:**
```bash
python3 -m grafana_normalizer plugins --env prd
```
- **Efektywne wtyczki dla konkretnego folderu i typu zasobu:**
```bash
python3 -m grafana_normalizer plugins --env prd --folder Applications/Checkout --kind AlertRule
```

### 5. Szybki test lokalny na `example_repo/grafana`
- **Podgląd delty Git:**
```bash
python3 -m grafana_normalizer plan --data-dir example_repo/grafana --base-ref HEAD --env dev --skip-gcx
```
- **Pełna normalizacja i walidacja offline wszystkich plików w katalogu:**
```bash
python3 -m grafana_normalizer plan --data-dir example_repo/grafana --skip-diff --env dev --skip-gcx
```

### 6. Testy jednostkowe, linter i kontrola typów (`pytest`, `ruff` & `pyright`)
```bash
uv run pytest -v
```

```bash
uv run ruff check grafana_normalizer tests
```

```bash
uv run pyright
```

---

## ⚙️ Centralna konfiguracja (`grafana_normalizer/config.py`)

Wszystkie domyślne ścieżki, limity walidacji oraz kanoniczne wersje API Kubernetes Grafany Cloud znajdują się w jednym pliku [`grafana_normalizer/config.py`](grafana_normalizer/config.py):

- **Ścieżki i binarka:** `DEFAULT_DATA_DIR = "grafana"`, `DEFAULT_OPERATIONS_DIR = "operations"`, `DEFAULT_GCX_BIN = "./gcx"`.
- **Struktura i limity folderów:**
  - `MAX_GRAFANA_FOLDER_DEPTH = 5` — folder główny (`L0`, np. `Applications/`) + maks. 4 poziomy podfolderów w Grafanie (`L1..L4`), zgodnie z limitem API Grafany.
  - `FOLDER_MANIFEST_NAME = "folder.yaml"`, `OWNER_FILE_NAME = "folder_owner.yaml"`, `MAX_FOLDER_OWNER_LENGTH = 6`.
  - `VALIDATING_EXCLUDE_FOLDERS: tuple[str, ...] = ()` — globalne wzorce ścieżek folderów pomijane przez wszystkie wtyczki walidujące (np. `("**/Sandbox", "Infrastructure/Lab")`).
  - `GRAFANA_LINK_HOSTS: tuple[str, ...] = ("*.grafana.net",)` — wzorce hostów Grafany Cloud zamieniane na ścieżki względne w linkach dashboardów przez `04_relative_grafana_links.py` i sprawdzane przez `01_validate_dashboard_links.py`.
- **Kanoniczne wersje API Grafany Cloud:**
  - `CANONICAL_FOLDER_API_VERSION = "folder.grafana.app/v1"`
  - `CANONICAL_DASHBOARD_V1_API_VERSION = "dashboard.grafana.app/v1"` *(klasyczne eksporty JSON v1)*
  - `CANONICAL_DASHBOARD_V2_API_VERSION = "dashboard.grafana.app/v2"` *(manifesty v2)*
  - `CANONICAL_ALERT_API_VERSION = "rules.alerting.grafana.app/v1beta1"` *(`AlertRule` i `RecordingRule`)*
  - `CANONICAL_IAM_API_VERSION = "iam.grafana.app/v0alpha1"` *(`ownerReferences` zespołu w `folder.yaml`)*

Gdy Grafana Cloud podbije którąś wersję API (np. `iam.grafana.app` lub `rules.alerting.grafana.app`), wystarczy zaktualizować jedną stałą w [`config.py`](grafana_normalizer/config.py).

---

## 🧩 Wtyczki CI (`mutating/` & `validating/` — deklaratywne filtry i `SEVERITY`)

`grafana_normalizer` ładuje aktywne pliki `*.py` alfabetycznie z dwóch płaskich katalogów (pliki zaczynające się od `_` lub `.` są pomijane jako szablony):
1. **`plugins/mutating/*.py`** — uruchamiane w trakcie normalizacji dla zasobów `Dashboard`, `AlertRule`, `RecordingRule`, `Folder` oraz zasobów globalnych z `operations/` (przed zapisem na dysk).
   - Domyślna [`01_dashboard_folder_tags.py`](grafana_normalizer/plugins/mutating/01_dashboard_folder_tags.py) dopisuje bazowe tagi do `spec.tags` dashboardów na podstawie folderu (`Applications/<App>` $\rightarrow$ `app`, `<slug>`; `Infrastructure/<Cloud>` $\rightarrow$ `infra`, `<slug>`, z opcjonalnym prefiksem `<env>`).
   - Domyślna [`02_strip_alert_panel_links.py`](grafana_normalizer/plugins/mutating/02_strip_alert_panel_links.py) usuwa z `AlertRule` niezarządzane powiązania z panelami dashboardów (`spec.panelRef` oraz `spec.annotations.__dashboardUid__` / `__panelId__`, w tym osierocone `__panelId__`), zachowując referencje wskazujące na zarządzane dashboardy z repozytorium (`d-...`).
   - Domyślna [`03_alertrule_folder_labels.py`](grafana_normalizer/plugins/mutating/03_alertrule_folder_labels.py) uzupełnia brakujące etykiety `spec.labels` w `AlertRule` na podstawie folderu (`Applications/<App>` $\rightarrow$ `domain: app`, `application: <slug>`; `Infrastructure/<Platform>` $\rightarrow$ `domain: infra`, `platform: <slug>`, bez nadpisywania ręcznych wartości autora).
   - Domyślna [`04_relative_grafana_links.py`](grafana_normalizer/plugins/mutating/04_relative_grafana_links.py) zamienia pełne adresy `*.grafana.net` (zgodnie z `GRAFANA_LINK_HOSTS`) w linkach dashboardów v1 i v2 (`spec.links`, linki paneli, `fieldConfig`, zwinięte wiersze `row`) na bezpieczne ścieżki względne `/...`, zachowując query string, zmienne `${...}` i fragmenty, a linki zewnętrzne/tagowe pozostawiając nietknięte.
   - Domyślna [`05_unpause_alertrules.py`](grafana_normalizer/plugins/mutating/05_unpause_alertrules.py) automatycznie usuwa flagi pauzy (`spec.paused` / `spec.isPaused`) z reguł `AlertRule`, chroniąc przed wdrożeniem alertów wyeksportowanych w stanie wstrzymanym (zawiera gotowy zakomentowany wariant `KINDS` dla `RecordingRule`).
2. **`plugins/validating/*.py`** — uruchamiane w trybie `plan` (oraz `plan --live`) **wyłącznie dla zasobów dodanych lub zmodyfikowanych (`CREATE` / `UPDATE`)**, dzięki czemu nowe reguły jakości nie blokują PR-ów z powodu nietkniętych starych plików.
   - Domyślna [`01_validate_dashboard_links.py`](grafana_normalizer/plugins/validating/01_validate_dashboard_links.py) działa wyłącznie jako `WARNING` (`SEVERITY = "warning"`) i ostrzega przed linkami zależnymi od stacka: zahardkodowanymi hostami `*.grafana.net`, krótkimi linkami `/goto/...` oraz niezarządzanymi UID-ami dashboardów (`/d/...`, `/d-solo/...`) i folderów (`/dashboards/f/...`), sugerując używanie linków opartych na tagach (`type: "dashboards"`).

### Deklaratywny nagłówek na górze wtyczki (wszystkie pola opcjonalne)
Wszystkie filtry ocenia sam loader **przed** wywołaniem `mutate()` / `validate()` — dzięki temu kod funkcji pozostaje krótki i wolny od `if`-ologii per stack:
- **`KINDS = ("AlertRule",)`** — ogranicza wtyczkę do wybranych typów zasobów (brak = wszystkie).
- **`ENVS = ("prd", "qua")`** / **`EXCLUDE_ENVS = ("tech",)`** — biała lub czarna lista stacków dla `--env` / `GRAFANA_ENV` (nazwy stacków są w pełni dowolne; brak = działa na każdym stacku).
- **`INCLUDE_FOLDERS = ("Applications",)`** / **`EXCLUDE_FOLDERS = ("**/Sandbox", "Infrastructure/Lab")`** — bezpieczne dopasowanie po segmentach ścieżki (`A/B` od roota wraz z podfolderami bez kolizji `Lab` vs `Lab2`, a `**/Nazwa` na dowolnym poziomie zagnieżdżenia). Globalne wykluczenia dla wszystkich walidatorów można też ustawić raz w `VALIDATING_EXCLUDE_FOLDERS` w [`config.py`](grafana_normalizer/config.py).
- **`SEVERITY = "warning"`** lub **`SEVERITY = {"default": "warning", "prd": "error"}`** *(tylko w `validating/`)* — steruje poziomem zgłoszeń tworzonych przez `ctx.issue("...")` (dodatkowo zawsze dostępne są jawne `ctx.warning(...)` i `ctx.error(...)`).
- **`DISABLED = True`** — szybkie wyłączenie wtyczki jedną linijką.
- **Ochrona przed literówkami:** loader waliduje nagłówki (łapie m.in. brak przecinka w krotce `KINDS = ("AlertRule")`, literówki typu `ENV` zamiast `ENVS` oraz brak klucza `"default"` w mapie `SEVERITY`).
- **`PluginContext`:** przekazuje `kind`, `name`, `title`, `canonical_folder`, `folder_segments`, `file_path`, `env`, `default_severity` oraz metody `ctx.issue(...)`, `ctx.warning(...)`, `ctx.error(...)` (zobacz szablon [`_example_alertrule_quality.py`](grafana_normalizer/plugins/validating/_example_alertrule_quality.py)):

```python
from typing import Any
from grafana_normalizer.models import ValidationIssue
from grafana_normalizer.plugins import PluginContext

KINDS = ("AlertRule",)
EXCLUDE_ENVS = ("tech",)
EXCLUDE_FOLDERS = ("**/Sandbox",)
SEVERITY = {"default": "warning", "prd": "error"}

def validate(manifest: dict[str, Any], ctx: PluginContext) -> list[ValidationIssue]:
    raw_spec = manifest.get("spec")
    spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
    raw_labels = spec.get("labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
    if not str(labels.get("severity", "")).strip():
        return [ctx.issue("AlertRule must define spec.labels.severity")]
    return []
```

---

## 👥 Właściciel folderu (`folder_owner.yaml`)

Aby przypisać zespół z Grafany jako właściciela folderu (**Team Folder**), wystarczy dodać w wybranym katalogu prosty plik `folder_owner.yaml` (normalizer nie modyfikuje go w aktywnych folderach, a użytkownik nadal nie edytuje `folder.yaml`):

```yaml
owner: L5A2
```

- Pole `owner` jest jedynym dozwolonym kluczem i jest walidowane — musi być niepustym tekstem o **maksymalnej długości 6 znaków** (`MAX_FOLDER_OWNER_LENGTH` w [`config.py`](grafana_normalizer/config.py), np. kod organizacyjny `L5A2` lub krótka nazwa zespołu `DevOps`).
- W trybie `plan` (gdy nie podano `--skip-gcx`) oraz `--live` handler [`resources/folder.py`](grafana_normalizer/resources/folder.py) pobiera listę zespołów z API docelowego stacka **jednorazowo na cały przebieg** (`gcx api /api/teams/search?perpage=1000&page=1`, z automatyczną paginacją powyżej 1000 zespołów), dopasowuje dokładnie kod po znaku `|` (bez kolizji prefiksów typu `L2B5` vs `L2B5I`) lub pełną nazwę zespołu i wpisuje `metadata.ownerReferences` do `folder.yaml` (wersją API IAM zarządza stała `CANONICAL_IAM_API_VERSION` w [`grafana_normalizer/config.py`](grafana_normalizer/config.py)).
- Jeśli zespół nie istnieje, wartość przekracza 6 znaków lub pasuje więcej niż jeden zespół, PR zostanie zablokowany czytelnym błędem walidacji.
- W trybie offline (`--skip-gcx`) walidowana jest składnia `folder_owner.yaml`, a dotychczasowe `ownerReferences` w `folder.yaml` jest zachowywane. Usunięcie `folder_owner.yaml` z katalogu usuwa `ownerReferences` z `folder.yaml` i odpina właściciela przy kolejnym wdrożeniu, a usunięcie wszystkich zasobów z katalogu sprząta pusty folder wraz z `folder.yaml` i `folder_owner.yaml`.

---

## 🧱 Modułowy rejestr zasobów (`grafana_normalizer/resources/`)

Obsługa każdego typu zasobu jest wydzielona do osobnego modułu dziedziczącego po `ResourceHandler` (rejestrowanego w `REGISTRY` w [`resources/__init__.py`](grafana_normalizer/resources/__init__.py)):
- **`ResourceScope.FOLDER`** (`--data-dir`, domyślnie `grafana/`): zasoby przypisane do folderów (`Folder`, `Dashboard`, `AlertRule`, `RecordingRule`, w przyszłości np. `Variable`).
- **`ResourceScope.GLOBAL`** (`--operations-dir`, domyślnie `operations/`): zasoby globalne stacka w płaskich podkatalogach `operations/<kategoria>/` (np. `operations/contactpoints/`), bez generowania `folder.yaml`.
- **Kontrakt `ResourceHandler`:** określa metadane (`kind`, `api_group`, `gcx_plural`, `uid_prefix`, `scope`, `apply_priority`, `supports_server_dry_run`, opcjonalny `operations_subdir`) oraz metody `detect(...)`, `normalize(...)` i opcjonalnie `canonicalize_spec(...)`, `validate_raw(...)`, `expand_candidates(...)`.
- Dodanie nowego zasobu wymaga wyłącznie utworzenia jednego pliku handlera w `grafana_normalizer/resources/` i zarejestrowania go w `REGISTRY` — parser, reconciler, planer Git diff, tryb `--live`, wtyczki oraz topologiczne kolejkowanie `gcx` obsłużą go automatycznie (zobacz kompletne przykłady `ContactPoint` i `Variable` w [`tests/test_resources_registry.py`](tests/test_resources_registry.py)).

---

## 🌿 Topologia gałęzi

1. **`main` (Domyślna gałąź repozytorium):**
   - Techniczna baza repozytorium. Nie jest powiązana z żadnym stackiem w Grafana Cloud (brak wdrożeń).
   - Z tej gałęzi GitHub Actions wyzwala nocny cron (`schedule`), który audytuje i naprawia drift (`--live`) na 3 środowiskach (`dev`, `tech`, `prd`).
2. **`prd`, `dev`, `tech` (Główne gałęzie środowiskowe):**
   - Odpowiadają 1:1 trzem stackom w Grafana Cloud.
   - Wszelkie zmiany lądują na nich wyłącznie przez Pull Requesty scalane metodą **Squash and merge**.
3. **Branche użytkowników (Feature branches):**
   - Rozpoczynają się od prefiksu środowiska (np. `dev/nowy-dashboard`, `tech/alert-cpu`, `prd/fix`) i celują w odpowiednią gałąź (`dev`, `tech` lub `prd`).

---

## ⚙️ Konfiguracja GitHub Actions

1. **W ustawieniach repozytorium GitHub (Settings $\rightarrow$ General $\rightarrow$ Pull Requests):**
   - ❌ **Odznacz:** `Allow merge commits` oraz `Allow rebase merging`.
   - ✅ **Zaznacz:** `Allow squash merging`.
   - 🏷️ **Ustaw:** *Default commit message* $\rightarrow$ **Pull request title**.
2. **Ochrona gałęzi (Settings $\rightarrow$ Branches):**
   - Dla gałęzi `prd`, `dev`, `tech` włącz regułę ochrony wymagającą status checka `Observability deploy`.
3. **Uprawnienia workflow (Settings $\rightarrow$ Actions $\rightarrow$ General):**
   - W sekcji *Workflow permissions* upewnij się, że zaznaczona jest opcja **Read and write permissions** (wymagane dla bota i nadawania statusów przez API).
