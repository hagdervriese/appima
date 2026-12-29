"""AI-assisted App Wizard dialog for discovering verified Linux install sources."""

from __future__ import annotations

import threading

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from appima.core.discovery import (
    AgyStatus,
    AppCandidate,
    DiscoveryResult,
    check_agy_status,
    discover_app_sources,
    launch_agy_login_in_terminal,
    launch_pacman_install_in_terminal,
)
from appima.core.manager import AppManager
from appima.gui.workers import TaskWorker


class _DiscoveryThread(QThread):
    status_changed = Signal(str)
    finished_result = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        query: str,
        *,
        use_agy: bool,
        github_token: str,
        cache_dir,
        apps_dir,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._query = query
        self._use_agy = use_agy
        self._github_token = github_token
        self._cache_dir = cache_dir
        self._apps_dir = apps_dir
        self.cancel_event = threading.Event()

    def run(self) -> None:
        try:
            res = discover_app_sources(
                self._query,
                use_agy=self._use_agy,
                github_token=self._github_token,
                cache_dir=self._cache_dir,
                apps_dir=self._apps_dir,
                status_cb=self.status_changed.emit,
                cancel_event=self.cancel_event,
            )
            if not self.cancel_event.is_set():
                self.finished_result.emit(res)
        except Exception as exc:
            if not self.cancel_event.is_set():
                self.failed.emit(str(exc))


class AppWizardDialog(QDialog):
    """Discover verified Linux install sources on demand (Direct -> Arch -> AppImage/Archive)."""

    def __init__(
        self,
        manager: AppManager,
        parent: QWidget | None = None,
        *,
        check_agy_on_open: bool = True,
    ) -> None:
        super().__init__(parent)
        self.manager = manager
        self.selected_candidate: AppCandidate | None = None
        self.launched_terminal_install: str = ""
        self._agy_status: AgyStatus | None = None
        self._agy_check_worker: TaskWorker | None = None
        self._discovery_thread: _DiscoveryThread | None = None
        self._pending_query: str = ""

        self.setWindowTitle("App Wizard")
        self.resize(680, 500)
        self.setMinimumSize(560, 420)
        self.setModal(True)
        self._build_ui()
        if check_agy_on_open:
            self._refresh_agy_status(start_search_after=False)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)

        heading = QLabel("App Wizard")
        heading.setStyleSheet("font-size: 16px; font-weight: 600;")
        root.addWidget(heading)

        subtitle = QLabel(
            "Enter an app name to search for verified Linux install sources, ranked by "
            "<b>1. Developer Direct</b> → <b>2. Official Arch Repo</b> → "
            "<b>3. AppImage / Archive</b> (Snap, Flatpak &amp; AUR excluded)."
        )
        subtitle.setWordWrap(True)
        subtitle.setTextFormat(Qt.TextFormat.RichText)
        subtitle.setStyleSheet("color: palette(placeholder-text);")
        root.addWidget(subtitle)

        # Search input row
        search_row = QHBoxLayout()
        search_row.setSpacing(8)
        self.query_edit = QLineEdit()
        self.query_edit.setPlaceholderText(
            "e.g. Thunderbird, FreeCAD, Obsidian, GIMP, Antigravity…"
        )
        self.query_edit.returnPressed.connect(self._on_find_clicked)
        search_row.addWidget(self.query_edit, 1)

        self.search_btn = QPushButton("Find Sources")
        self.search_btn.setDefault(True)
        self.search_btn.clicked.connect(self._on_find_clicked)
        search_row.addWidget(self.search_btn)
        root.addLayout(search_row)

        # agy AI row (status + connect button when not signed in)
        agy_row = QHBoxLayout()
        agy_row.setSpacing(10)
        self.use_agy_chk = QCheckBox("Use agy AI search")
        self.use_agy_chk.setChecked(True)
        agy_row.addWidget(self.use_agy_chk)

        self.agy_status_label = QLabel("Checking agy status…")
        self.agy_status_label.setStyleSheet(
            "font-size: 11px; color: palette(placeholder-text);"
        )
        agy_row.addWidget(self.agy_status_label, 1)

        self.agy_login_btn = QPushButton("Connect agy…")
        self.agy_login_btn.setVisible(False)
        self.agy_login_btn.clicked.connect(
            lambda _checked=False: self._open_agy_login_terminal()
        )
        agy_row.addWidget(self.agy_login_btn)
        root.addLayout(agy_row)

        # Progress bar & status
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(False)
        root.addWidget(self.progress_bar)

        self.status_label = QLabel("Enter an app name and press Enter or click Find Sources.")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("font-size: 12px; color: palette(placeholder-text);")
        root.addWidget(self.status_label)

        # Results list
        self.results_list = QListWidget()
        self.results_list.setWordWrap(True)
        self.results_list.setSpacing(4)
        self.results_list.currentItemChanged.connect(self._on_selection_changed)
        self.results_list.itemDoubleClicked.connect(lambda _item: self._on_action_clicked())
        root.addWidget(self.results_list, 1)

        # Bottom action row
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        btn_row.addStretch(1)
        btn_row.addWidget(self.close_btn)

        self.action_btn = QPushButton("Use in Add App")
        self.action_btn.setEnabled(False)
        self.action_btn.clicked.connect(self._on_action_clicked)
        btn_row.addWidget(self.action_btn)
        root.addLayout(btn_row)

        self.query_edit.setFocus()

    def _cancel_active_tasks(self) -> None:
        if self._discovery_thread and self._discovery_thread.isRunning():
            self._discovery_thread.cancel_event.set()
            self._discovery_thread.wait(2000)
        if self._agy_check_worker and self._agy_check_worker.isRunning():
            self._agy_check_worker.wait(5000)

    def closeEvent(self, event: QCloseEvent) -> None:
        self._cancel_active_tasks()
        super().closeEvent(event)

    def accept(self) -> None:
        self._cancel_active_tasks()
        super().accept()

    def reject(self) -> None:
        self._cancel_active_tasks()
        super().reject()

    def _set_searching(self, searching: bool) -> None:
        self.query_edit.setEnabled(not searching)
        self.search_btn.setEnabled(not searching)
        self.use_agy_chk.setEnabled(
            not searching and (self._agy_status is None or self._agy_status.installed)
        )
        self.progress_bar.setVisible(searching)

    def _refresh_agy_status(self, *, start_search_after: bool) -> None:
        apps_dir = self.manager.config.apps_dir
        self._agy_check_worker = TaskWorker(
            lambda: check_agy_status(extra_search_dirs=[apps_dir]),
            parent=self,
        )
        self._agy_check_worker.finished_ok.connect(
            lambda st: self._on_agy_status_checked(st, start_search_after=start_search_after)
        )
        self._agy_check_worker.failed.connect(
            lambda err: self._on_agy_status_failed(err, start_search_after=start_search_after)
        )
        self._agy_check_worker.start()

    def _apply_agy_status_ui(self, status: AgyStatus) -> None:
        self._agy_status = status
        if not status.installed:
            self.use_agy_chk.setChecked(False)
            self.use_agy_chk.setEnabled(False)
            self.agy_status_label.setText("agy CLI not found (Official Arch & GitHub search still active)")
            self.agy_login_btn.setVisible(False)
        elif status.authenticated:
            self.use_agy_chk.setEnabled(True)
            self.agy_status_label.setText("Connected to your Antigravity account")
            self.agy_login_btn.setVisible(False)
        else:
            self.use_agy_chk.setEnabled(True)
            self.agy_status_label.setText("Not connected to your account yet")
            self.agy_login_btn.setVisible(True)

    def _on_agy_status_checked(
        self, status: AgyStatus, *, start_search_after: bool
    ) -> None:
        self._apply_agy_status_ui(status)
        if not start_search_after:
            return

        query = self._pending_query
        self._pending_query = ""
        if not query:
            self._set_searching(False)
            return

        if not self.use_agy_chk.isChecked():
            self._launch_discovery(query, use_agy=False)
            return

        if not status.installed:
            self._launch_discovery(query, use_agy=False)
            return

        if not status.authenticated:
            self._set_searching(False)
            self._prompt_agy_sign_in(query, status)
            return

        self._launch_discovery(query, use_agy=True)

    def _on_agy_status_failed(
        self, err: str, *, start_search_after: bool
    ) -> None:
        self.agy_status_label.setText(f"Could not check agy status ({err})")
        if start_search_after:
            query = self._pending_query
            self._pending_query = ""
            if query:
                self._launch_discovery(query, use_agy=False)
            else:
                self._set_searching(False)

    def _prompt_agy_sign_in(self, query: str, status: AgyStatus | None = None) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Connect agy Account")
        box.setText("Antigravity CLI (agy) is not connected to your account yet.")
        box.setInformativeText(
            "Open agy in a terminal now to connect your account so AI source search can run?"
        )
        btn_open = box.addButton(
            "Open Terminal to Sign In", QMessageBox.ButtonRole.AcceptRole
        )
        btn_without = box.addButton(
            "Search Without AI", QMessageBox.ButtonRole.ActionRole
        )
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_open)
        box.exec()

        clicked = box.clickedButton()
        if clicked == btn_open:
            self._open_agy_login_terminal(status.binary if status else None)
        elif clicked == btn_without and query:
            self._launch_discovery(query, use_agy=False)

    def _open_agy_login_terminal(self, binary=None) -> None:
        target_bin = binary or (self._agy_status.binary if self._agy_status else None)
        ok, msg = launch_agy_login_in_terminal(
            target_bin, extra_search_dirs=[self.manager.config.apps_dir]
        )
        if ok:
            self.status_label.setText(msg)
        else:
            QMessageBox.warning(self, "Could not open terminal", msg)

    def _on_find_clicked(self) -> None:
        query = self.query_edit.text().strip()
        if not query:
            self.status_label.setText("Please enter an application name first.")
            return

        self._cancel_active_tasks()
        self.results_list.clear()
        self._on_selection_changed(None, None)

        if self.use_agy_chk.isChecked():
            # Always re-verify agy auth right before searching (picks up recent login)
            self._pending_query = query
            self._set_searching(True)
            self.status_label.setText("Checking agy account connection…")
            self._refresh_agy_status(start_search_after=True)
        else:
            self._launch_discovery(query, use_agy=False)

    def _launch_discovery(self, query: str, *, use_agy: bool) -> None:
        self._set_searching(True)
        self.status_label.setText(f"Searching verified sources for '{query}'…")

        thread = _DiscoveryThread(
            query,
            use_agy=use_agy,
            github_token=self.manager.config.github_token,
            cache_dir=self.manager.paths.cache_dir,
            apps_dir=self.manager.config.apps_dir,
            parent=self,
        )
        thread.status_changed.connect(self.status_label.setText)
        thread.finished_result.connect(self._on_search_done)
        thread.failed.connect(self._on_search_failed)
        self._discovery_thread = thread
        thread.start()

    def _managed_sources_and_names(self) -> tuple[set[str], set[str]]:
        apps = self.manager.list_apps()
        sources = {
            a.source_url.strip().lower().rstrip("/")
            for a in apps
            if a.source_url
        }
        names = {a.name.strip().lower() for a in apps if a.name}
        return sources, names

    def _on_search_done(self, result: DiscoveryResult) -> None:
        self._set_searching(False)
        self.results_list.clear()

        if result.agy_auth_required:
            self.agy_status_label.setText("Not connected to your account yet")
            self.agy_login_btn.setVisible(True)

        managed_sources, managed_names = self._managed_sources_and_names()

        if not result.candidates:
            note_txt = f" ({' · '.join(result.notes)})" if result.notes else ""
            self.status_label.setText(
                f"No verified Developer Direct, Official Arch, or AppImage/Archive sources found for '{result.query}'.{note_txt}"
            )
            if result.agy_auth_required:
                self._prompt_agy_sign_in(result.query, self._agy_status)
            return

        for cand in result.candidates:
            ver_part = f"  v{cand.version}" if cand.version else ""
            via_part = "  [agy AI]" if cand.via_agy else ""
            already_managed = (
                not cand.is_arch
                and (
                    cand.source.strip().lower().rstrip("/") in managed_sources
                    or cand.app_name.strip().lower() in managed_names
                )
            )
            managed_part = "  ✓ Already in appima" if already_managed else ""

            if cand.is_arch:
                dest_line = f"→ Terminal install: sudo pacman -S {cand.source}"
            else:
                pat_part = f"  (filter: {cand.asset_pattern})" if cand.asset_pattern else ""
                dest_line = f"→ appima (~/Apps): {cand.source}{pat_part}"

            text = (
                f"[{cand.badge}]  {cand.title}{ver_part}{via_part}{managed_part}\n"
                f"    {dest_line}\n"
                f"    {cand.description}"
            )
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, cand)
            self.results_list.addItem(item)

        self.results_list.setCurrentRow(0)

        summary = f"Found {len(result.candidates)} verified source(s) for '{result.query}'."
        if result.notes:
            summary += "  " + " · ".join(result.notes)
        self.status_label.setText(summary)

        if result.agy_auth_required:
            self._prompt_agy_sign_in("", self._agy_status)

    def _on_search_failed(self, err: str) -> None:
        self._set_searching(False)
        self.status_label.setText(f"Search failed: {err}")

    def _current_candidate(self) -> AppCandidate | None:
        item = self.results_list.currentItem()
        if item is None:
            return None
        cand = item.data(Qt.ItemDataRole.UserRole)
        return cand if isinstance(cand, AppCandidate) else None

    def _on_selection_changed(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None,
    ) -> None:
        cand = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
        if not isinstance(cand, AppCandidate):
            self.action_btn.setEnabled(False)
            self.action_btn.setText("Use in Add App")
            return
        self.action_btn.setEnabled(True)
        if cand.is_arch:
            self.action_btn.setText(f"Install '{cand.source}' via pacman…")
        else:
            self.action_btn.setText("Use in Add App")

    def _on_action_clicked(self) -> None:
        cand = self._current_candidate()
        if cand is None:
            return

        if cand.is_arch:
            ok, msg = launch_pacman_install_in_terminal(cand.source)
            if ok:
                self.launched_terminal_install = msg
                self.accept()
            else:
                QMessageBox.information(self, "Arch pacman install", msg)
            return

        self.selected_candidate = cand
        self.accept()
