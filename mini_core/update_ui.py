"""Nonblocking update check and explicit browser download prompt."""
from PySide6.QtCore import QObject, QThread, QTimer, Slot, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QInputDialog, QLineEdit, QMessageBox

from .updates import UpdateAuthRequired, UpdateError, check_latest, load_token, save_token, RELEASES_URL
from .version import APP_VERSION


class UpdateThread(QThread):
    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = root

    def run(self):
        try:
            release = check_latest(APP_VERSION, load_token(self.root))
            result = ('ok', release)
        except UpdateAuthRequired as exc:
            result = ('auth', str(exc))
        except UpdateError as exc:
            result = ('error', str(exc))
        except Exception:
            # Never show request headers, command output or a token in errors.
            result = ('error', '檢查更新失敗，請稍後再試。')
        self.result = result


class UpdateController(QObject):
    def __init__(self, window, root, button):
        super().__init__(window)
        self.window, self.root, self.button = window, root, button
        self.thread = None
        self.closing = False
        self.timer = QTimer(window)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(lambda: self.check(manual=False))
        self.button.clicked.connect(lambda: self.check(manual=True))
        menu = window.menuBar().addMenu('更新')
        menu.addAction('檢查更新', lambda: self.check(manual=True))
        menu.addAction('設定 GitHub 授權', self.configure_token)
        menu.addAction('開啟 Releases', lambda: QDesktopServices.openUrl(QUrl(RELEASES_URL)))

    def schedule(self):
        self.timer.start(1000)

    def check(self, manual=False):
        if self.closing or (self.thread and self.thread.isRunning()):
            return
        self.manual = manual
        self.button.setEnabled(False)
        self.button.setText('檢查中…')
        thread = UpdateThread(self.root, self.window)
        self.thread = thread
        thread.finished.connect(self.finished)
        thread.start()

    @Slot()
    def finished(self):
        thread = self.thread
        self.thread = None
        self.button.setEnabled(True)
        self.button.setText('檢查更新')
        result = thread.result
        thread.deleteLater()
        if self.closing:
            self.window.close()
        else:
            self.handle_result(result)

    def handle_result(self, result):
        if self.closing:
            return
        status, value = result
        if status == 'auth' and self.manual:
            self.window.log.appendPlainText('[更新] ' + value)
            self.configure_token()
        elif status != 'ok':
            self.window.log.appendPlainText('[更新] ' + value)
            if self.manual:
                QMessageBox.information(self.window, '檢查更新', value)
        elif value is None:
            if self.manual:
                QMessageBox.information(self.window, '檢查更新', f'目前 v{APP_VERSION} 已是最新版本。')
        else:
            box = QMessageBox(self.window)
            box.setWindowTitle('發現新版本')
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setText(f'目前版本：v{APP_VERSION}\n最新版本：v{value.version}\n\n前往瀏覽器下載新版，下載時需登入有倉庫權限的 GitHub 帳號。')
            download = box.addButton('前往下載', QMessageBox.ButtonRole.AcceptRole)
            box.addButton('稍後', QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() == download:
                QDesktopServices.openUrl(QUrl(value.download_url))

    def configure_token(self):
        if self.closing or (self.thread and self.thread.isRunning()):
            return
        token, accepted = QInputDialog.getText(
            self.window, 'GitHub 更新授權',
            '請輸入你自己的 GitHub token，帳號需有 mini_tool 倉庫存取權。\n倉庫擁有者：Fine-grained token 選此倉庫，Contents 設為 Read-only。\n受邀協作者：若無法選取此倉庫，可使用具 repo 權限的 classic token。\n僅儲存於這台電腦，之後會自動使用。',
            QLineEdit.EchoMode.Password)
        if not accepted or not token.strip():
            return
        try:
            save_token(self.root, token)
        except (OSError, UpdateError):
            QMessageBox.information(self.window, 'GitHub 更新授權', '無法儲存授權，請確認輸入與設定資料夾的寫入權限。')
            return
        self.check(manual=True)

    def prepare_close(self):
        self.timer.stop()
        self.closing = True
        if self.thread and self.thread.isRunning():
            self.window.hide()
            return False
        return True
