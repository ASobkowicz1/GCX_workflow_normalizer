# Grafana Observability as Code (GCX GitOps Workflow)

Produkcyjne środowisko GitOps do zarządzania zasobami Grafany (Dashboardy, Foldery wielopoziomowe: folder główny + maks. 4 poziomy zagnieżdżonych podfolderów, Alert Rules oraz Recording Rules) przy użyciu oficjalnego narzędzia **Grafana CLI (`gcx`)**, silnika normalizacji w Pythonie (`grafana_normalizer`) oraz **GitHub Actions**.

---

## 🎯 Architektura produkcyjna ("Skała")

W środowisku produkcyjnym, w którym foldery zarządzane z repozytorium są chronione przed edycją w UI (brak roli Editor dla użytkowników) oraz wszystkie zmiany przechodzą przez Pull Requesty:

1. **Główny silnik wdrożeniowy (`grafana_normalizer/`):**
   - Oparty na precyzyjnym **Git Diff** (wdraża wyłącznie zasoby dotknięte w danym PR lub commicie).
   - **Minimalny blast radius:** zmiana jednego alertu dotyka tylko tego jednego alertu i trwa 2–3 sekundy.
   - **Odporność na błędy (404 Not Found ignore):** jeśli zasób został wcześniej usunięty lub nie istnieje, polecenie `delete` nie przerywa wdrożenia.
   - **Bezpiecznik `--skip-diff`:** możliwość jednorazowego przetworzenia lub wypchnięcia wszystkich zasobów z katalogu (np. pełny audyt offline z `--skip-gcx`, bootstrap nowego stacka lub Disaster Recovery). Nie kasuje zasobów w Grafanie.

2. **Czyste i bezobsługowe flow dla programisty (PR & Squash Merge):**
   - Programista wrzuca surowy plik JSON lub YAML i tworzy PR. Nie instaluje lokalnie Pythona ani `gcx`.
   - GitHub Actions w **jednym przebiegu** porządkuje pliki, tworzy commit bota (`chore(grafana_normalizer): normalize ...`), nadaje mu status `success` przez GitHub API (brak blokady branch protection i brak drugiego przebiegu CI) oraz wkleja plan zmian do komentarza PR.
   - Scalenie do brancha docelowego (`prd`, `dev`, `tech`) odbywa się wyłącznie metodą **Squash and merge**, dzięki czemu do historii produkcyjnej trafia dokładnie jeden czysty commit.

---

## 📂 Struktura katalogów

```text
├── .github/
│   └── workflows/
│       └── grafana-observability.yml   # Główny pipeline GitHub Actions (Plan, Bot-Commit, Deploy, Full-Push)
├── grafana/                            # Katalog z zasobami Grafany (L1 Foldery -> Podfoldery -> Zasoby)
│   ├── PRD - Applications/
│   │   ├── folder.yaml
│   │   ├── folder_owner.yaml           # Opcjonalny właściciel folderu (`owner: L5A2`, maks. 6 znaków)
│   │   ├── d-series-active.yaml
│   │   ├── a-error-rate.yaml
│   │   └── r-request-rate.yaml
│   └── PRD - Infrastructure/
│       ├── folder.yaml
│       └── Usage/
│           ├── folder.yaml
│           └── d-active-users.yaml
├── grafana_normalizer/                 # Główny pakiet produkcyjny GitOps
│   ├── cli.py                          # Punkt wejścia (tryby: plan, deploy; flagi: --skip-diff, --plugins-dir, --no-plugins)
│   ├── planner.py                      # Budowanie delty Git, kolejkowanie komend GCX i raport Terraform-style
│   ├── reconciler.py                   # Silnik normalizacji plików, deterministycznych UID i drzewa folderów
│   ├── transformer.py                  # Konwersja zasobów do kanonicznych manifestów API Grafany (v1 / v2 / v1beta1)
│   ├── parser.py                       # Szybkie parsowanie JSON/YAML (CSafeLoader / CSafeDumper) i detekcja typów plików
│   ├── paths.py                        # Kanonizacja ścieżek, slugi i walidacja głębokości (folder główny + maks. 4 podfoldery)
│   ├── models.py                       # Dataklasy i typy
│   └── plugins/                        # Dynamiczny system wtyczek CI (ładowanych alfabetycznie)
│       ├── loader.py                   # Loader i kontekst zasobu (PluginContext)
│       ├── mutating/                   # Wtyczki wzbogacające manifest (01_dashboard_folder_tags.py, _02_strip_alert_panel_links.py)
│       └── validating/                 # Wtyczki kontroli jakości zasobów z PR (np. szablon _example_alertrule_quality.py)
├── tests/                              # Zestaw testów jednostkowych (pytest)
└── grafana-live-sync/                  # Osobne narzędzie audytu/synchronizacji ze stanem żywym (własne README.md)
```

---

## 🚀 Użycie lokalne

### 1. Wymagania
- Python $\ge$ 3.10
- Zainstalowane zależności przez `uv sync` (lub `pip install pyyaml pytest ruff`)
- Binarka `gcx` (opcjonalnie, jeśli chcesz uruchomić walidację serwerową)

### 2. Tryb Plan (normalizacja + wtyczki + walidacja + podsumowanie zmian)
```bash
python3 -m grafana_normalizer plan --repo-root . --data-dir grafana --base-ref origin/prd --gcx-bin gcx
```

Opcjonalnie można wskazać własny katalog wtyczek (`--plugins-dir`) lub całkowicie je wyłączyć (`--no-plugins`):
```bash
python3 -m grafana_normalizer plan --repo-root . --data-dir grafana --base-ref HEAD --plugins-dir ./my_plugins --skip-gcx
```

Pełna normalizacja i walidacja offline **wszystkich** zasobów w ścieżce (bez `git diff` — działa również na luźnym folderze całkowicie poza repozytorium Git):
```bash
python3 -m grafana_normalizer plan --data-dir /sciezka/do/folderu --skip-diff --skip-gcx
```

### 3. Tryb Deploy (wdrożenie delty po scaleniu)
```bash
python3 -m grafana_normalizer deploy --repo-root . --data-dir grafana --base-ref HEAD~1 --target-ref HEAD --gcx-bin gcx
```

### 4. Wymuszenie pełnego wypchnięcia zasobów (`--skip-diff`)
Wypycha 100% plików z katalogu do Grafany bez liczenia `git diff` (bez usuwania czegokolwiek). Przydatne przy onboardingu lub Disaster Recovery:
```bash
python3 -m grafana_normalizer deploy --repo-root . --data-dir grafana --skip-diff --gcx-bin gcx
```

### 5. Testowanie lokalne na katalogu przykładowym (`example_repo/grafana`)
Możesz przetestować działanie planera na załączonych danych przykładowych:
```bash
python3 -m grafana_normalizer plan --repo-root . --data-dir example_repo/grafana --base-ref HEAD --skip-gcx
```

### 6. Testy jednostkowe i linter (`pytest` & `ruff`)
```bash
uv run pytest -v
```

```bash
uv run ruff check grafana_normalizer grafana-live-sync tests
```

---

## 🧩 Wtyczki CI (`mutating` & `validating`)

`grafana_normalizer` automatycznie wykrywa i uruchamia pliki `*.py` w kolejności **alfabetycznej** w dwóch fazach (pliki zaczynające się od `_` są pomijane — służą jako szablony lub nieaktywne wtyczki):

1. **`grafana_normalizer/plugins/mutating/*.py`** — uruchamiane w trakcie normalizacji dla zasobów `Dashboard`, `AlertRule`, `RecordingRule` oraz `Folder` (przed zapisem na dysk i bot-commitem w PR). Domyślna wtyczka [`01_dashboard_folder_tags.py`](grafana_normalizer/plugins/mutating/01_dashboard_folder_tags.py) dopisuje bazowe tagi do `spec.tags` dashboardów na podstawie folderu:
   - `Applications/<App>` (oraz opcjonalnie `<env> Applications/<App>` / `<env> - Applications/<App>`) $\rightarrow$ `app`, `<slug aplikacji>` (np. `frontend`),
   - `Infrastructure/<Cloud>` (oraz opcjonalnie `<env> Infrastructure/<Cloud>` / `<env> - Infrastructure/<Cloud>`) $\rightarrow$ `infra`, `<slug podfolderu>` (np. `azure`, `aws`).
   - Dołączony nieaktywny szablon [`_02_strip_alert_panel_links.py`](grafana_normalizer/plugins/mutating/_02_strip_alert_panel_links.py) usuwa z `AlertRule` powiązania do paneli dashboardów (`spec.panelRef` oraz `spec.annotations.__dashboardUid__` / `__panelId__`) — wystarczy usunąć `_` z początku nazwy pliku, aby go włączyć.
2. **`grafana_normalizer/plugins/validating/*.py`** — uruchamiane w trybie `plan` **wyłącznie dla zasobów dodanych lub zmodyfikowanych w PR (`CREATE`/`UPDATE`)**, również dla `Folder`, dzięki czemu nowe reguły jakości nie blokują PR-ów z powodu starych, nietkniętych plików. Zgłoszone `ctx.warning(...)` pojawiają się w komentarzu PR, a `ctx.error(...)` blokują merge kodem wyjścia `1`.

---

## 👥 Właściciel folderu (`folder_owner.yaml`)

Aby przypisać zespół z Grafany jako właściciela folderu (**Team Folder**), wystarczy dodać w wybranym katalogu prosty plik `folder_owner.yaml` (normalizer nie modyfikuje go w aktywnych folderach, a użytkownik nadal nie edytuje `folder.yaml`):

```yaml
owner: L5A2
```

- Pole `owner` jest walidowane — musi być niepustym tekstem o **maksymalnej długości 6 znaków** (np. kod organizacyjny `L5A2` lub krótka nazwa zespołu `DevOps`).
- W trybie `plan` (gdy nie podano `--skip-gcx`) normalizer odpytuje API docelowego stacka przez `gcx api /api/teams/search` (z cache'em w pamięci), dopasowuje zespół po kodzie organizacyjnym po znaku `|` (np. `Cloud Operations Team | L5A2`) lub po pełnej nazwie zespołu i wpisuje właściwy dla danego stacka blok `metadata.ownerReferences` do `folder.yaml` (wersją API IAM zarządza pojedyncza stała `CANONICAL_IAM_API_VERSION` w `transformer.py`).
- Jeśli zespół nie istnieje, wartość przekracza 6 znaków lub pasuje więcej niż jeden zespół, PR zostanie zablokowany czytelnym błędem walidacji.
- W trybie offline (`--skip-gcx`) walidowana jest składnia `folder_owner.yaml`, a dotychczasowe `ownerReferences` w `folder.yaml` jest zachowywane. Usunięcie `folder_owner.yaml` z katalogu usuwa `ownerReferences` z `folder.yaml` i odpina właściciela przy kolejnym wdrożeniu, a usunięcie wszystkich zasobów z katalogu sprząta również pusty folder wraz z `folder.yaml` i `folder_owner.yaml`.

Przykład nowej wtyczki walidującej (np. `grafana_normalizer/plugins/validating/01_alertrule_quality.py`, wzorowanej na [`_example_alertrule_quality.py`](grafana_normalizer/plugins/validating/_example_alertrule_quality.py)):

```python
from typing import Any
from grafana_normalizer.models import ValidationIssue
from grafana_normalizer.plugins import PluginContext

def validate(manifest: dict[str, Any], ctx: PluginContext) -> list[ValidationIssue]:
    if ctx.kind != "AlertRule":
        return []
    raw_spec = manifest.get("spec")
    spec: dict[str, Any] = raw_spec if isinstance(raw_spec, dict) else {}
    raw_labels = spec.get("labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
    if not str(labels.get("severity", "")).strip():
        return [ctx.error("AlertRule must define spec.labels.severity")]
    return []
```

---

## 🌿 Topologia gałęzi

1. **`main` (Domyślna gałąź repozytorium):**
   - Techniczna baza repozytorium. Nie jest powiązana z żadnym stackiem w Grafana Cloud (brak wdrożeń).
   - Z tej gałęzi GitHub Actions wyzwala nocny cron (`schedule`), który dynamicznie audytuje i naprawia drift na 3 środowiskach (`dev`, `tech`, `prd`).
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

---

## 🔄 Audyt dryfu na żywo (`grafana-live-sync`)

Szczegółowa dokumentacja niezależnego narzędzia synchronizacji ze stanem żywym znajduje się w [`grafana-live-sync/README.md`](grafana-live-sync/README.md). Podstawowe wywołania:

```bash
python3 grafana-live-sync/live_sync/cli.py plan --repo-root . --data-dir grafana --gcx-bin gcx --summary-file plan.md
```

```bash
python3 grafana-live-sync/live_sync/cli.py deploy --repo-root . --data-dir grafana --gcx-bin gcx --summary-file plan.md
```
