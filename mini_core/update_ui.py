"""Background update checks, verified downloads and restart-to-install UI."""
from PySide6.QtCore import QObject, QProcess, QThread, QTimer, Signal, Slot, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from .auto_update import (UpdateCancelled, application_bundle, consume_result, discard,
                          launch_installer, load_pending, prepare_update)
from .updates import UpdateError, check_latest, RELEASES_URL
from .version import APP_VERSION


class UpdateThread(QThread):
    def run(self):
        try:
            self.result = ('ok', check_latest(APP_VERSION))
        except UpdateError as exc:
            self.result = ('error', str(exc))
        except Exception:
            self.result = ('error', '檢查更新失敗，請稍後再試。')


class DownloadThread(QThread):
    progress = Signal(int)

    def __init__(self, release, target, parent=None):
        super().__init__(parent)
        self.release, self.target = release, target

    def run(self):
        try:
            plan = prepare_update(self.release, self.target, progress=self.progress.emit,
                                  cancelled=self.isInterruptionRequested)
            self.result = ('ok', plan)
        except UpdateCancelled as exc:
            self.result = ('cancelled', str(exc))
        except UpdateError as exc:
            self.result = ('error', str(exc))
        except Exception:
            self.result = ('error', '準備更新失敗，舊版仍保留，請稍後重試。')


class InstallThread(QThread):
    def __init__(self, plan, parent=None):
        super().__init__(parent)
        self.plan = plan

    def run(self):
        try:
            self.helper = launch_installer(self.plan)
            self.result = ('ok', None)
        except UpdateError as exc:
            self.result = ('error', str(exc))
        except Exception:
            self.result = ('error', '無法啟動更新程序，舊版仍保留。')


class UpdateController(QObject):
    def __init__(self, window, button):
        super().__init__(window)
        self.window, self.button = window, button
        self.thread = self.download_thread = self.install_thread = None
        self.closing = self.installing = False
        self.pending = load_pending(application_bundle())
        self.timer = QTimer(window)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.check(manual=False))
        self.notice_timer = QTimer(window)
        self.notice_timer.setSingleShot(True)
        self.notice_timer.timeout.connect(self.report_install_result)
        self.button.clicked.connect(self.button_clicked)
        menu = window.menuBar().addMenu('更新')
        menu.addAction('檢查更新', lambda: self.check(manual=True))
        menu.addAction('開啟 Releases', lambda: QDesktopServices.openUrl(QUrl(RELEASES_URL)))
        self.refresh_button()

    def schedule(self):
        self.timer.start(1000)
        self.notice_timer.start(2000)

    def batch_running(self):
        process = self.window.process
        return bool(process and process.state() != QProcess.ProcessState.NotRunning)

    def set_installing(self, value):
        self.installing = value
        self.window.start.setEnabled(not value and not self.batch_running())

    def refresh_button(self):
        if self.download_thread:
            self.button.setText('取消下載')
            self.button.setEnabled(True)
        elif self.install_thread:
            self.button.setText('準備安裝…')
            self.button.setEnabled(False)
        elif self.thread:
            self.button.setText('檢查中…')
            self.button.setEnabled(False)
        else:
            self.button.setText('安裝更新' if self.pending else '檢查更新')
            self.button.setEnabled(True)

    def button_clicked(self):
        if self.download_thread:
            self.download_thread.requestInterruption()
            self.button.setEnabled(False)
            self.button.setText('取消中…')
        elif self.pending:
            self.offer_install()
        else:
            self.check(manual=True)

    def check(self, manual=False):
        if self.closing or self.thread or self.installing:
            return
        self.manual = manual
        self.thread = UpdateThread(self.window)
        self.thread.finished.connect(self.finished)
        self.refresh_button()
        self.thread.start()

    @Slot()
    def finished(self):
        thread, self.thread = self.thread, None
        result = thread.result
        thread.deleteLater()
        self.refresh_button()
        if self.closing:
            self.window.close()
        else:
            self.handle_result(result)

    def handle_result(self, result):
        if self.closing:
            return
        status, value = result
        if status != 'ok':
            self.window.log.appendPlainText('[更新] ' + value)
            if self.manual:
                QMessageBox.information(self.window, '檢查更新', value)
        elif value is None:
            if self.manual:
                QMessageBox.information(self.window, '檢查更新', f'目前 v{APP_VERSION} 已是最新版本。')
        elif self.pending and self.pending.version == value.version:
            self.offer_install()
        else:
            automatic = bool(application_bundle() and value.sha256 and value.size)
            box = QMessageBox(self.window)
            box.setWindowTitle('發現新版本')
            box.setTextFormat(Qt.TextFormat.PlainText)
            detail = '可直接在工具內下載，完成後重新啟動並自動替換舊版。' if automatic else '目前執行方式或此版本的校驗資訊不支援工具內更新。請使用正式 App 版本與完整的更新封裝。'
            box.setText(f'目前版本：v{APP_VERSION}\n最新版本：v{value.version}\n\n{detail}')
            install = box.addButton('下載更新', QMessageBox.ButtonRole.AcceptRole) if automatic else None
            box.addButton('稍後', QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if install is not None and box.clickedButton() == install:
                self.start_download(value)

    def require_idle(self):
        if self.batch_running():
            QMessageBox.information(self.window, '更新', '請先等待目前的註冊或充值批次完成，再安裝更新。')
            return False
        return True

    def start_download(self, release):
        if self.closing or self.installing or not self.require_idle():
            return
        target = application_bundle()
        if target is None:
            QMessageBox.information(self.window, '下載更新', '請使用正式 App 版本進行工具內更新。')
            return
        if self.pending:
            discard(self.pending)
            self.pending = None
        self.set_installing(True)
        self.window.update_progress.setRange(0, 100)
        self.window.update_progress.setValue(0)
        self.window.update_progress.setFormat('下載更新：%p%')
        self.window.update_progress.show()
        self.window.progress.hide()
        self.window.log.appendPlainText(f'[更新] 正在下載 v{release.version}，完成後自動解壓與檢查。')
        self.download_thread = DownloadThread(release, target, self.window)
        self.download_thread.progress.connect(self.download_progress)
        self.download_thread.finished.connect(self.download_finished)
        self.refresh_button()
        self.download_thread.start()

    @Slot(int)
    def download_progress(self, percent):
        if self.download_thread and not self.download_thread.isInterruptionRequested():
            percent = max(0, min(100, percent))
            if percent < 100:
                self.window.update_progress.setValue(percent)
                self.button.setText('取消下載')
            else:
                self.window.update_progress.setValue(100)
                self.window.update_progress.setFormat('下載完成，正在解壓與檢查…')
                self.button.setText('取消準備更新')

    @Slot()
    def download_finished(self):
        thread, self.download_thread = self.download_thread, None
        status, value = thread.result
        if thread.isInterruptionRequested() and status == 'ok':
            discard(value)
            status, value = 'cancelled', '已取消下載更新。'
        thread.deleteLater()
        self.window.update_progress.hide()
        self.window.progress.setVisible(self.window.project.currentData() != 'shared')
        self.set_installing(False)
        if status == 'ok':
            self.pending = value
            self.window.log.appendPlainText(f'[更新] v{value.version} 已下載並通過檢查。')
        else:
            self.window.log.appendPlainText('[更新] ' + value)
        self.refresh_button()
        if self.closing:
            self.window.close()
        elif status == 'ok':
            self.offer_install()
        elif status == 'error':
            QMessageBox.information(self.window, '下載更新', value)

    def offer_install(self):
        if self.closing or self.installing or not self.pending or not self.require_idle():
            return
        box = QMessageBox(self.window)
        box.setWindowTitle('準備安裝更新')
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(f'v{self.pending.version} 已下載完成。\n重新啟動後會自動替換舊版，設定與結果檔案會保留。')
        restart = box.addButton('重新啟動並更新', QMessageBox.ButtonRole.AcceptRole)
        box.addButton('稍後', QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() == restart:
            self.install_now()

    def install_now(self):
        if self.closing or self.installing or not self.pending or not self.require_idle():
            return
        self.set_installing(True)
        self.install_thread = InstallThread(self.pending, self.window)
        self.install_thread.finished.connect(self.install_finished)
        self.refresh_button()
        self.install_thread.start()

    @Slot()
    def install_finished(self):
        thread, self.install_thread = self.install_thread, None
        status, value = thread.result
        thread.deleteLater()
        if status == 'ok':
            self.window.close()
            return
        self.set_installing(False)
        self.window.log.appendPlainText('[更新] ' + value)
        if self.pending and not self.pending.lock.exists() and not self.pending.backup.exists():
            discard(self.pending)
            self.pending = None
        self.refresh_button()
        if self.closing:
            self.window.close()
        else:
            QMessageBox.information(self.window, '安裝更新', value)

    @Slot()
    def report_install_result(self):
        result = consume_result()
        if not result or self.closing:
            return
        if result['status'] == 'installed':
            self.window.log.appendPlainText(f'[更新] 已更新至 v{result["version"]}。')
        else:
            message = '新版未能正常啟動，已還原舊版。' if result['status'] == 'rolled_back' else '更新未完成，請重新下載或安裝。'
            self.pending = load_pending(application_bundle())
            self.refresh_button()
            self.window.log.appendPlainText('[更新] ' + message)
            QMessageBox.information(self.window, '更新結果', message)

    def prepare_close(self):
        self.timer.stop()
        self.notice_timer.stop()
        self.closing = True
        if self.download_thread:
            self.download_thread.requestInterruption()
        if any(thread and thread.isRunning() for thread in (self.thread, self.download_thread, self.install_thread)):
            self.window.hide()
            return False
        return True
