# SPDX-License-Identifier: GPL-3.0-or-later
"""Wtyczka synchronizująca opisy na arkuszach IngeTrazo z bazą danych (projekty + obiekty na layoutach)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

API_ROOT = "http://127.0.0:3000/api/ingetrazo"


def _http_get_json(url: str):
    """Wykonuje żądanie GET z ominięciem systemowego proxy i parsuje JSON."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "IngeTrazo-Database-Sync/2.0",
            "Accept": "application/json",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=5) as response:
        if response.status != 200:
            raise RuntimeError(f"Serwer zwrócił kod HTTP {response.status}")
        return json.loads(response.read().decode("utf-8"))


def _apply_placeholders(template: str, data: dict) -> str:
    """Podmienia znaczniki {klucz} w tekście na wartości ze słownika danych."""
    lower_data = {str(k).lower(): ("" if v is None else str(v)) for k, v in data.items()}

    def replacer(match: re.Match) -> str:
        key = match.group(1).strip().lower()
        if key in lower_data:
            return lower_data[key]
        return match.group(0)

    return re.sub(r"\{([^{}]+)\}", replacer, template)


def _get_sheet_saved_meta(comp) -> dict:
    """Odczytuje zapisane metadane arkusza (project_id, object_id, szablony) z cajetin.list_name."""
    cajetin = getattr(comp, "cajetin", None)
    lname = getattr(cajetin, "list_name", "") or ""
    if lname.startswith("DB_META:"):
        try:
            return json.loads(lname[8:])
        except Exception:
            pass
    if lname.startswith("TPL_MAP:"):
        try:
            return {"templates": json.loads(lname[8:])}
        except Exception:
            pass
    return {}


def _save_sheet_meta(comp, meta: dict) -> None:
    """Zapisuje metadane arkusza w cajetin.list_name, aby przetrwały zapis pliku .igz."""
    cajetin = getattr(comp, "cajetin", None)
    if cajetin is not None:
        try:
            cajetin.list_name = "DB_META:" + json.dumps(meta, ensure_ascii=False)
        except Exception:
            pass


def _sync_single_composition(comp, merged_data: dict, project_id: int, object_id: int | None) -> int:
    """Aktualizuje pola tabelki oraz bloki tekstowe jednego arkusza na podstawie połączonych danych projektu i obiektu."""
    lower_data = {str(k).lower(): ("" if v is None else str(v)) for k, v in merged_data.items()}
    updated_fields = 0

    # 1. Tabelka rysunkowa (cajetin.campos -> lista par [etykieta, wartość])
    cajetin = getattr(comp, "cajetin", None)
    campos = getattr(cajetin, "campos", None)
    meta = _get_sheet_saved_meta(comp)
    saved_templates = meta.get("templates", {})
    if not isinstance(saved_templates, dict):
        saved_templates = {}

    if cajetin is not None and campos:
        for idx, row in enumerate(campos):
            if isinstance(row, (list, tuple)) and len(row) >= 2:
                idx_key = str(idx)
                label_raw = str(row[0])
                val_raw = str(row[1])

                # Wariant A: Etykieta w lewej kolumnie odpowiada nazwie klucza z bazy
                clean_label = label_raw.strip().lower().strip("{}").strip()
                if clean_label in lower_data:
                    if isinstance(row, list):
                        row[1] = str(lower_data[clean_label])
                    updated_fields += 1
                    continue

                # Wariant B: Znacznik {klucz} w prawej kolumnie
                template = saved_templates.get(idx_key, "")
                if not template and "{" in val_raw and "}" in val_raw:
                    template = val_raw
                    saved_templates[idx_key] = template

                if template:
                    new_val = _apply_placeholders(template, merged_data)
                    if isinstance(row, list) and new_val != val_raw:
                        row[1] = str(new_val)
                    updated_fields += 1

    # Zapisujemy metadane wyboru projektu i obiektu w tym arkuszu
    meta["project_id"] = project_id
    meta["object_id"] = object_id
    meta["templates"] = saved_templates
    _save_sheet_meta(comp, meta)

    # 2. Bloki tekstowe na arkuszu (comp.texts -> TextoItem)
    texts = list(getattr(comp, "texts", None) or [])
    for item in texts:
        current_text = getattr(item, "text", "")
        list_name = getattr(item, "list_name", "") or ""

        template = ""
        if list_name.startswith("TPL:"):
            template = list_name[4:]
        elif "{" in current_text and "}" in current_text:
            template = current_text
            item.list_name = f"TPL:{template}"

        if template:
            new_text = _apply_placeholders(template, merged_data)
            if new_text != current_text:
                item.text = str(new_text)
            updated_fields += 1

    return updated_fields

class ProjectObjectSyncDialog(QDialog):
    """Okno wyszukiwania projektu po fragmencie nazwy oraz przypisania obiektów do arkuszy."""

    def __init__(self, viewport, parent=None) -> None:
        super().__init__(parent)
        self._viewport = viewport
        self._scene = viewport.scene
        self._compositions = list(getattr(self._scene, "compositions", None) or [])
        self._current_project_data: dict = {}
        self._current_objects: list[dict] = []

        # Timer opóźniający wyszukiwanie (debounce 300 ms) podczas pisania
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(300)
        self._search_timer.timeout.connect(self._execute_search)

        self.setWindowTitle("Synchronizacja projektu i obiektów z bazą")
        self.setMinimumWidth(580)
        self.setMinimumHeight(420)

        layout = QVBoxLayout(self)

        # Sekcja wyszukiwania i wyboru projektu
        form = QFormLayout()

        self._search_input = QLineEdit()
        self._search_input.setPlaceholderText("Wpisz min. 3 znaki nazwy projektu lub numer ID...")
        self._search_input.textChanged.connect(self._on_search_text_changed)
        form.addRow("Szukaj projektu:", self._search_input)

        self._project_combo = QComboBox()
        self._project_combo.currentIndexChanged.connect(self._on_project_changed)
        form.addRow("Wybrany projekt:", self._project_combo)

        layout.addLayout(form)

        # Tabela przypisania obiektów do layoutów
        layout.addWidget(QLabel("Przypisz obiekt budowlany do poszczególnych arkuszy (layoutów):"))
        self._table = QTableWidget(len(self._compositions), 2)
        self._table.setHorizontalHeaderLabels(["Arkusz (Layout)", "Przypisany obiekt z projektu"])
        self._table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self._table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self._table.verticalHeader().setVisible(False)
        layout.addWidget(self._table)

        hint = QLabel(
            "Wskazówka: Pola projektu wpisuj jako {nazwa}, a pola obiektu z prefiksem {obiekt_nazwa}."
        )
        hint.setStyleSheet("color: #666; font-size: 11px;")
        layout.addWidget(hint)

        # Przyciski akcji
        btn_layout = QHBoxLayout()
        self._sync_btn = QPushButton("Aktualizuj wszystkie arkusze")
        self._sync_btn.setDefault(True)
        self._sync_btn.clicked.connect(self._on_sync)

        cancel_btn = QPushButton("Zamknij")
        cancel_btn.clicked.connect(self.reject)

        btn_layout.addStretch()
        btn_layout.addWidget(cancel_btn)
        btn_layout.addWidget(self._sync_btn)
        layout.addLayout(btn_layout)

        # Jeśli plik miał już wcześniej przypisany projekt, od razu go wczytujemy
        self._load_initial_saved_project()

    def _detect_saved_project_id(self) -> int | None:
        """Sprawdza, jaki projekt był ostatnio przypisany do tego pliku."""
        saved = getattr(self._scene, "db_project_id", None)
        if saved is not None:
            return int(saved)
        for comp in self._compositions:
            meta = _get_sheet_saved_meta(comp)
            if meta.get("project_id") is not None:
                return int(meta["project_id"])
        return None

    def _load_initial_saved_project(self) -> None:
        """Wczytuje zapisany wcześniej projekt przy otwarciu okna (bez konieczności ponownego szukania)."""
        saved_pid = self._detect_saved_project_id()
        if saved_pid is None:
            self._project_combo.addItem("-- Wpisz min. 3 litery powyżej, aby wyszukać --", None)
            self._populate_sheets_table()
            return

        try:
            payload = _http_get_json(f"{API_ROOT}/projekt/{saved_pid}")
            proj = payload.get("projekt", {})
            if proj:
                self._current_project_data = proj
                self._current_objects = payload.get("obiekty", [])
                self._project_combo.blockSignals(True)
                self._project_combo.clear()
                label = f"[{proj['id']}] {proj.get('nazwa', 'Bez nazwy')}"
                self._project_combo.addItem(label, int(proj["id"]))
                self._project_combo.blockSignals(False)
                self._populate_sheets_table()
        except Exception:
            self._project_combo.addItem("-- Wpisz min. 3 litery powyżej, aby wyszukać --", None)
            self._populate_sheets_table()

    def _on_search_text_changed(self, text: str) -> None:
        """Uruchamia odliczanie 300 ms po zmianie tekstu w polu wyszukiwania."""
        query = text.strip()
        if len(query) >= 3 or query.isdigit():
            self._search_timer.start()
        else:
            self._search_timer.stop()

    def _execute_search(self) -> None:
        """Wysyła zapytanie z wpisaną frazą do API Node.js i wypełnia listę pasujących projektów."""
        query = self._search_input.text().strip()
        if len(query) < 3 and not query.isdigit():
            return

        try:
            encoded_q = urllib.parse.quote(query)
            projects = _http_get_json(f"{API_ROOT}/projekty?q={encoded_q}")

            self._project_combo.blockSignals(True)
            self._project_combo.clear()

            if not projects:
                self._project_combo.addItem(f"-- Brak wyników dla: '{query}' --", None)
                self._project_combo.blockSignals(False)
                self._current_project_data = {}
                self._current_objects = []
                self._populate_sheets_table()
                return

            for proj in projects:
                pid = int(proj["id"])
                label = f"[{pid}] {proj.get('nazwa', 'Bez nazwy')}"
                self._project_combo.addItem(label, pid)

            self._project_combo.blockSignals(False)
            self._project_combo.setCurrentIndex(0)
            self._on_project_changed(0)

        except Exception as e:
            QMessageBox.warning(
                self,
                "Błąd wyszukiwania",
                f"Nie udało się wyszukać projektów:\n{str(e)}",
            )

    def _on_project_changed(self, index: int) -> None:
        """Po wyborze projektu z listy pobiera jego dane i obiekty."""
        if index < 0:
            return
        project_id = self._project_combo.itemData(index)
        if project_id is None:
            return

        try:
            payload = _http_get_json(f"{API_ROOT}/projekt/{project_id}")
            self._current_project_data = payload.get("projekt", {})
            self._current_objects = payload.get("obiekty", [])
            self._populate_sheets_table()
        except Exception as e:
            QMessageBox.warning(
                self,
                "Błąd pobierania projektu",
                f"Nie udało się pobrać obiektów dla projektu ID {project_id}:\n{str(e)}",
            )

    def _populate_sheets_table(self) -> None:
        """Wypełnia tabelę layoutów wraz z listami rozwijanymi obiektów."""
        for row_idx, comp in enumerate(self._compositions):
            sheet_name = getattr(comp, "name", f"Arkusz {row_idx + 1}")
            name_item = QTableWidgetItem(sheet_name)
            name_item.setFlags(name_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self._table.setItem(row_idx, 0, name_item)

            obj_combo = QComboBox()
            obj_combo.addItem("-- Tylko dane projektu (bez obiektu) --", None)

            meta = _get_sheet_saved_meta(comp)
            saved_oid = meta.get("object_id")
            select_obj_idx = 0

            for o_idx, obj in enumerate(self._current_objects, start=1):
                oid = int(obj["id"])
                oname = obj.get("nazwa") or obj.get("rodzaj") or f"Obiekt #{oid}"
                obj_combo.addItem(f"{oname} (ID: {oid})", oid)
                if saved_oid is not None and int(saved_oid) == oid:
                    select_obj_idx = o_idx

            obj_combo.setCurrentIndex(select_obj_idx)
            self._table.setCellWidget(row_idx, 1, obj_combo)

    def _on_sync(self) -> None:
        """Łączy dane projektu z wybranym dla każdego arkusza obiektem i aktualizuje rysunki."""
        idx = self._project_combo.currentIndex()
        project_id = self._project_combo.itemData(idx) if idx >= 0 else None
        if project_id is None:
            QMessageBox.warning(self, "Brak projektu", "Wyszukaj i wybierz projekt z listy.")
            return

        project_id = int(project_id)
        try:
            setattr(self._scene, "db_project_id", project_id)
        except Exception:
            pass

        objects_by_id = {int(o["id"]): o for o in self._current_objects}
        total_updated = 0

        for row_idx, comp in enumerate(self._compositions):
            combo = self._table.cellWidget(row_idx, 1)
            selected_oid = combo.currentData() if isinstance(combo, QComboBox) else None

            merged_data = dict(self._current_project_data)
            if selected_oid is not None and int(selected_oid) in objects_by_id:
                obj_dict = objects_by_id[int(selected_oid)]
                for k, v in obj_dict.items():
                    merged_data[f"obiekt_{k}"] = v

            total_updated += _sync_single_composition(comp, merged_data, project_id, selected_oid)

        if hasattr(self._viewport, "update"):
            self._viewport.update()
        win = self._viewport.window()
        if win and hasattr(win, "update"):
            win.update()

        QMessageBox.information(
            self,
            "Synchronizacja zakończona",
            f"Zaktualizowano {total_updated} pól na {len(self._compositions)} arkuszach.\n"
            "Zapisz plik modelu (Ctrl+S), aby utrwalić przypisania obiektów do arkuszy.",
        )
        self.accept()

def run_sync(viewport) -> None:
    """Punkt wyjścia wywoływany przez narzędzie w menu Extensions."""
    dialog = ProjectObjectSyncDialog(viewport, parent=viewport.window())
    dialog.exec()
