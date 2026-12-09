"""PySide6 desktop entry point."""
import json
import sys
import time
import base64
from pathlib import Path

from PySide6.QtCore import QProcess, Qt, QUrl, QRegularExpression, QTimer
from PySide6.QtGui import QColor, QDesktopServices, QIcon, QIntValidator, QPalette, QPixmap, QRegularExpressionValidator
from dotenv import dotenv_values
from mini_core.deposit import parse_amount
from mini_core.app_paths import DATA_ROOT, RESOURCE_ROOT, ensure_user_settings, worker_arguments, results_directory
from mini_core.update_ui import UpdateController
from mini_core.version import APP_VERSION
from mini_core.address_generator_ui import AddressGeneratorWidget
from mini_core.smooth_progress import SmoothProgressBar

from PySide6.QtWidgets import (
    QApplication, QComboBox, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListView, QMainWindow, QPlainTextEdit,
    QProgressBar, QPushButton, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget, QAbstractItemView, QSizePolicy, QStyleFactory,
    QDialog, QDialogButtonBox,
)

ROOT = DATA_ROOT


def brief_result(event):
    prefix = ''
    if 'depth' in event:
        depth = int(event['depth'])
        prefix = '最上級 · ' if depth == 0 else f'第 {depth} 層 · '
    message = str(event.get('message', ''))
    if event.get('status') == '成功':
        if event.get('task') == '一鍵托管':
            return '托管成功'
        if event.get('project') == '股票' and 'depth' in event:
            return prefix + ('建立成功' if int(event['depth']) == 0 else '上級設定成功')
        if event.get('deposit_status') == '成功' or event.get('order_status') == 'SUCCESS' or '充值成功' in message:
            return prefix + '充值成功'
        return prefix + ('建立成功' if prefix else '註冊成功')
    if '查詢逾時' in message or 'Read timed out' in message or 'read timeout' in message:
        return prefix + ('後台查詢逾時' if 'exadmin.' in message else '連線讀取逾時')
    reasons = [('餘額未符合預期', '餘額核對失敗'), ('流水', '流水核對失敗'),
               ('尚未充值', '尚未充值'), ('未充值', '未充值'), ('綁定已停止', '未綁定'),
               ('DNS 錯誤', 'DNS 解析失敗'), ('NameResolutionError', 'DNS 解析失敗'),
               ('Failed to resolve', 'DNS 解析失敗'), ('登入', '登入驗證失敗'),
               ('註冊', '註冊失敗'), ('上級', '上下級核對失敗')]
    for key, summary in reasons:
        if key in message:
            return prefix + summary
    return prefix + '執行失敗（查看詳情）'


class ReadableComboBox(QComboBox):
    def __init__(self):
        super().__init__()
        # Use Qt's popup rendering instead of the narrow native macOS menu.
        style = QStyleFactory.create("Fusion")
        style.setParent(self)
        self.setStyle(style)
        view = QListView()
        view.setStyle(style)
        view.setTextElideMode(Qt.TextElideMode.ElideNone)
        view.setStyleSheet("""
            QListView { background: #ffffff; color: #23344d;
                border: 1px solid #94a3b8; padding: 4px;
                selection-background-color: #1d4ed8; selection-color: #ffffff; }
            QListView::item { background: #ffffff; color: #23344d;
                min-height: 30px; padding: 4px 10px; }
            QListView::item:selected { background: #1d4ed8; color: #ffffff; }
        """)
        self.setView(view)
        self.setMinimumWidth(220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)

    def showPopup(self):
        text_width = max((self.fontMetrics().horizontalAdvance(self.itemText(i))
                          for i in range(self.count())), default=0)
        self.view().setMinimumWidth(max(self.width(), text_width + 64, 220))
        super().showPopup()


class Window(QMainWindow):
    def __init__(self):
        super().__init__()
        # Keep popup and text-selection colors consistent in macOS dark mode.
        palette = self.palette()
        colors = {
            QPalette.ColorRole.Window: "#f5f7fb",
            QPalette.ColorRole.WindowText: "#23344d",
            QPalette.ColorRole.Base: "#ffffff",
            QPalette.ColorRole.AlternateBase: "#edf2f9",
            QPalette.ColorRole.Text: "#23344d",
            QPalette.ColorRole.Button: "#ffffff",
            QPalette.ColorRole.ButtonText: "#23344d",
            QPalette.ColorRole.Highlight: "#1d4ed8",
            QPalette.ColorRole.HighlightedText: "#ffffff",
            QPalette.ColorRole.PlaceholderText: "#64748b",
        }
        for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive,
                      QPalette.ColorGroup.Disabled):
            for role, color in colors.items():
                palette.setColor(group, role, QColor(color))
        self.setPalette(palette)
        self.setWindowTitle(f"Mini Tool · v{APP_VERSION}")
        self.resize(880, 720)
        self.process = None
        self.buffer = b""
        self.result_path = None
        self.completed = False
        self.started_at = None
        self.elapsed_reported = False
        self.success = self.failed = 0
        body = QWidget()
        self.setCentralWidget(body)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(28, 24, 28, 24)
        layout.setSpacing(14)
        title = QLabel("小工具")
        title.setStyleSheet("font-size: 25px; font-weight: 700")
        heading = QHBoxLayout()
        heading.addWidget(title)
        heading.addStretch()
        self.check_updates = QPushButton('檢查更新')
        heading.addWidget(self.check_updates)
        layout.addLayout(heading)
        form = QFormLayout()
        form.setFormAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.project = ReadableComboBox()
        self.project.addItem('交易所', 'exchange')
        self.project.addItem('股票', 'stock')
        self.project.addItem('共用', 'shared')
        form.addRow('專案選擇', self.project)
        self.task = ReadableComboBox()
        self.task.addItem("帳號註冊", "register")
        self.task.addItem("既有帳號充值", "deposit_existing")
        self.task.addItem("新建帳號充值", "deposit_new")
        self.task.addItem("建立上下級帳號", "hierarchy")
        self.task.addItem('一鍵托管', 'custody')
        form.addRow("執行功能", self.task)
        self.env = ReadableComboBox()
        self.env.addItem("SIT", "sit")
        self.env.addItem("QAT", "qat")
        form.addRow("執行環境", self.env)
        self.mode = ReadableComboBox()
        self.mode.addItem("郵箱註冊", "email")
        self.mode.addItem("手機註冊", "phone")
        form.addRow("帳號類型", self.mode)
        self.count = QLineEdit()
        self.count.setPlaceholderText("1～1000")
        self.count.setValidator(QIntValidator(1, 1000, self.count))
        form.addRow("註冊數量", self.count)
        self.custody_hint = QLabel('輸入托管筆數 1～1000 · 口令 : panda。\n自動建立同筆數的新帳號，保存登入資訊後，每個帳號托管一筆。')
        self.custody_hint.setWordWrap(True)
        form.addRow('托管說明', self.custody_hint)
        self.levels = QLineEdit()
        self.levels.setPlaceholderText("1～20，不含最上級")
        self.levels.setValidator(QIntValidator(1, 20, self.levels))
        form.addRow("下級層數", self.levels)
        self.hierarchy_hint = QLabel("先建立帳號，再由後台逐筆綁定上下級。\n輸入 20：最上級 + 20 個下級，共 21 個帳號。")
        self.hierarchy_hint.setWordWrap(True)
        form.addRow("層數說明", self.hierarchy_hint)
        self.country_code = QLineEdit()
        self.country_code.setPlaceholderText("1")
        self.country_code.setValidator(QIntValidator(1, 99999, self.country_code))
        form.addRow("手機國碼", self.country_code)
        self.account = QLineEdit()
        self.account.setPlaceholderText("輸入欲充值的郵箱或手機號碼（不含國碼）")
        form.addRow("登入帳號", self.account)
        self.password = QLineEdit()
        self.password.setEchoMode(QLineEdit.EchoMode.Normal)
        self.password.setPlaceholderText("輸入登入密碼")
        form.addRow("登入密碼", self.password)
        self.amount = QLineEdit()
        self.amount.setPlaceholderText("上限 999999 USDT，留空預設 100")
        form.addRow("充值金額", self.amount)
        self.deposit_hint = QLabel("人工入款 · USDT (TRC20) · TxId 1\n完成後台充值審核，核對前台餘額、充值紀錄與流水。")
        self.deposit_hint.setWordWrap(True)
        form.addRow("充值內容", self.deposit_hint)
        self.form = form
        layout.addLayout(form)
        self.address_generator = AddressGeneratorWidget(self)
        self.address_generator.hide()
        layout.addWidget(self.address_generator)
        actions = QHBoxLayout()
        self.actions = actions
        self.start = QPushButton("開始註冊")
        self.start.setObjectName("primary")
        self.start.clicked.connect(self.start_batch)
        self.stop = QPushButton("停止後續註冊")
        self.stop.setEnabled(False)
        self.stop.clicked.connect(self.stop_batch)
        self.open_results = QPushButton("開啟結果資料夾")
        self.open_results.clicked.connect(self.show_results)
        actions.addWidget(self.start)
        actions.addWidget(self.stop)
        actions.addStretch()
        self.open_settings = QPushButton("開啟設定資料夾")
        self.open_settings.clicked.connect(self.show_settings)
        actions.addWidget(self.open_settings)
        actions.addWidget(self.open_results)
        layout.addLayout(actions)
        self.update_progress = QProgressBar()
        self.update_progress.setRange(0, 100)
        self.update_progress.setFormat("下載更新：%p%")
        self.update_progress.hide()
        layout.addWidget(self.update_progress)
        self.progress = SmoothProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        layout.addWidget(self.progress)
        self.status = QLabel("準備就緒 · 請輸入 1～1000 筆")
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["序號", "ID", "帳號", "密碼", "狀態", "說明"])
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().hide()
        layout.addWidget(self.table, 1)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(2000)
        self.log.setMaximumHeight(115)
        self.log.setPlaceholderText("執行訊息將顯示於此")
        layout.addWidget(self.log)
        self.shared_spacer = QWidget()
        self.shared_spacer.hide()
        layout.addWidget(self.shared_spacer, 1)
        self.updater = UpdateController(self, self.check_updates)
        self.task.currentIndexChanged.connect(self.update_task)
        self.project.currentIndexChanged.connect(self.update_project)
        self.mode.currentIndexChanged.connect(self.update_task)
        self.env.currentIndexChanged.connect(self.load_country_code)
        self.validation_fields = (self.count, self.account, self.password, self.country_code, self.amount, self.levels)
        for field in self.validation_fields:
            field.textChanged.connect(lambda _text, field=field: self.clear_corrected_field(field))
        self.load_country_code()
        self.update_task()
        self.setStyleSheet("""
            QMainWindow { background: #f5f7fb; }
            QDialog, QMessageBox, QInputDialog { background: #f5f7fb; color: #23344d; }
            QDialog QLabel { background: transparent; color: #23344d; }
            QLabel { color: #23344d; }
            QLineEdit, QComboBox, QSpinBox, QPlainTextEdit, QTableWidget {
                background: white; color: #23344d; border: 1px solid #d4dce8;
                border-radius: 6px; padding: 6px;
                selection-background-color: #1d4ed8; selection-color: #ffffff;
            }
            QComboBox { combobox-popup: 0; }
            QComboBox QAbstractItemView {
                background: #ffffff; color: #23344d;
                border: 1px solid #94a3b8; padding: 4px;
                selection-background-color: #1d4ed8; selection-color: #ffffff;
                outline: 0;
            }
            QComboBox QAbstractItemView::item { min-height: 30px; padding: 4px 10px; }
            QComboBox QAbstractItemView::item:selected {
                background: #1d4ed8; color: #ffffff;
            }
            QComboBox:focus, QLineEdit:focus { border: 1px solid #1d4ed8; }
            QComboBox:disabled, QLineEdit:disabled {
                background: #e4e9f1; color: #64748b;
            }
            QLineEdit[invalid="true"], QLineEdit[invalid="true"]:focus {
                border: 2px solid #dc2626; color: #b91c1c;
                placeholder-text-color: #b91c1c; padding: 5px;
            }
            QLabel#status[error="true"] { color: #b91c1c; }
            QLabel#status[working="true"] { color: #2563eb; font-weight: 600; }
            QPushButton { padding: 9px 15px; border: 1px solid #c9d3e3;
                border-radius: 6px; background: white; color: #23344d; }
            QPushButton#primary { background: #2563eb; color: white; border: none; }
            QPushButton:disabled { background: #e4e9f1; color: #8490a2; }
            QProgressBar { border: 1px solid #d4dce8; border-radius: 5px;
                text-align: center; color: #23344d; background: white; }
            QProgressBar::chunk { background: #93c5fd; }
            QHeaderView::section { background: #edf2f9; color: #23344d;
                border: none; padding: 7px; }
        """)

    @staticmethod
    def set_flag(widget, name, value):
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    def clear_errors(self):
        for field in self.validation_fields:
            self.set_flag(field, "invalid", False)
        self.set_flag(self.status, "error", False)

    def show_error(self, message, fields=()):
        self.set_flag(self.status, 'working', False)
        for field in fields:
            self.set_flag(field, "invalid", True)
        self.set_flag(self.status, "error", True)
        self.status.setText(message)
        self.status.show()
        if fields:
            fields[0].setFocus()

    def clear_corrected_field(self, field):
        if not field.property("invalid"):
            return
        if field is self.amount:
            try:
                parse_amount(field.text())
                valid = True
            except ValueError:
                valid = False
        else:
            valid = field.hasAcceptableInput() if field in (self.count, self.country_code, self.levels) else bool(field.text().strip())
        if valid:
            self.set_flag(field, "invalid", False)
            if not any(widget.property("invalid") for widget in self.validation_fields):
                self.set_flag(self.status, "error", False)
                self.status.setText("輸入已修正，請按開始執行。")

    def load_country_code(self):
        values = dotenv_values(ROOT / f".env.{self.env.currentData()}", interpolate=False)
        self.country_code.setText((values.get("REGISTER_COUNTRY_CODE") or "1").lstrip("+"))

    def update_project(self):
        stock = self.project.currentData() == 'stock'
        shared = self.project.currentData() == 'shared'
        for widget in (self.task, self.env, self.mode):
            widget.blockSignals(True)
            widget.clear()
        self.task.addItem('提現地址產生器' if shared else ('後台建立測試帳號' if stock else '帳號註冊'),
                          'address_generator' if shared else 'register')
        self.env.addItem('SIT', 'sit')
        if stock:
            self.mode.addItem('郵箱註冊', 'email')
            self.mode.addItem('手機註冊', 'phone')
            self.mode.setCurrentIndex(1)
            self.task.addItem('建立上下級帳號', 'hierarchy')
        elif not shared:
            self.env.addItem('QAT', 'qat')
            self.mode.addItem('郵箱註冊', 'email')
            self.mode.addItem('手機註冊', 'phone')
            self.task.addItem('既有帳號充值', 'deposit_existing')
            self.task.addItem('新建帳號充值', 'deposit_new')
            self.task.addItem('建立上下級帳號', 'hierarchy')
            self.task.addItem('一鍵托管', 'custody')
        for widget in (self.task, self.env, self.mode):
            widget.blockSignals(False)
        self.load_country_code()
        self.update_task()

    def update_task(self):
        self.clear_errors()
        task = self.task.currentData()
        shared = self.project.currentData() == 'shared'
        custody = task == 'custody'
        self.form.setRowVisible(self.custody_hint, custody)
        self.address_generator.setVisible(shared)
        self.shared_spacer.setVisible(shared)
        self.status.setVisible(not shared)
        self.form.setRowVisible(self.env, not shared)
        if shared:
            for widget in (self.mode, self.count, self.levels, self.hierarchy_hint,
                           self.account, self.password, self.country_code, self.deposit_hint, self.amount):
                self.form.setRowVisible(widget, False)
        for widget in (self.stop, self.open_settings, self.open_results, self.progress, self.table, self.log):
            widget.setVisible(not shared)
        if shared:
            self.address_generator.actions.insertWidget(0, self.start)
            self.start.setText('產生地址')
            self.status.clear()
            return
        self.actions.insertWidget(0, self.start)
        stock = self.project.currentData() == 'stock'
        existing = task == "deposit_existing"
        if not stock:
            self.mode.setItemText(0, "郵箱登入" if existing else "郵箱註冊")
            self.mode.setItemText(1, "手機登入" if existing else "手機註冊")
        self.form.setRowVisible(self.mode, True)
        deposit = task in ("deposit_existing", "deposit_new")
        self.form.setRowVisible(self.count, task in ("register", "deposit_new") or custody)
        self.form.setRowVisible(self.levels, task == "hierarchy")
        self.form.setRowVisible(self.hierarchy_hint, task == "hierarchy")
        self.hierarchy_hint.setText(
            '先建立帳號，再逐層以上級完整帳號設定關係。\n輸入 20：最上級 + 20 個下級，共 21 個帳號。'
            if stock else
            '先建立帳號，再由後台逐筆綁定上下級。\n輸入 20：最上級 + 20 個下級，共 21 個帳號。')
        self.form.labelForField(self.count).setText('托管筆數' if custody else ("新建帳號數量" if task == "deposit_new" else "註冊數量"))
        self.form.setRowVisible(self.account, existing)
        self.form.setRowVisible(self.password, existing)
        self.form.setRowVisible(self.country_code, existing and self.mode.currentData() == "phone")
        self.form.setRowVisible(self.deposit_hint, not stock and (deposit or task == "hierarchy"))
        self.form.setRowVisible(self.amount, not stock and (deposit or task == "hierarchy"))
        self.form.labelForField(self.amount).setText("每個帳號充值金額" if task == "hierarchy" else ("每筆充值金額" if task == "deposit_new" else "充值金額"))
        self.amount.setPlaceholderText("選填，留空不充值；上限 999999 USDT" if task == "hierarchy" else "上限 999999 USDT，留空預設 100")
        self.deposit_hint.setText(
            "留空只建立上下級；填寫金額後，全部帳號（含最上級）各充值該金額。\n關係全部綁定成功後，才開始充值並核對入帳。"
            if task == "hierarchy" else
            "人工入款 · USDT (TRC20) · TxId 1\n完成後台充值審核，核對前台餘額、充值紀錄與流水。")
        self.start.setText("開始註冊" if task == "register" else ("建立上下級帳號" if task == "hierarchy" else "開始充值驗證"))
        if stock and task == 'register':
            self.start.setText('開始建立帳號')
        if custody:
            self.start.setText('開始托管')
        self.stop.setText("停止後續註冊" if task == "register" else "停止後續步驟")
        if custody:
            self.status.setText('準備就緒 · 請輸入 1～1000 筆托管數量')
        elif task == "register":
            self.status.setText("準備就緒 · 請輸入 1～1000 筆")
        elif task == "deposit_new":
            self.status.setText("準備就緒 · 每個新帳號各充值一筆")
        elif task == "hierarchy":
            self.status.setText("準備就緒 · 輸入 1～20 層下級，另建立 1 個最上級")
        else:
            self.status.setText("準備就緒，每次驗證一個帳號、一筆充值")

    def busy(self, active):
        self.set_flag(self.status, 'working', active)
        for widget in (self.project, self.task, self.env, self.mode, self.count, self.account, self.password, self.country_code, self.amount, self.levels, self.start):
            widget.setEnabled(not active)
        self.stop.setEnabled(active)
        if self.updater.installing:
            self.start.setEnabled(False)

    def start_batch(self):
        if self.updater.installing:
            self.show_error('正在準備更新，請完成或取消更新後再執行。')
            return
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            return
        task = self.task.currentData()
        self.clear_errors()
        if task == 'address_generator':
            self.status.clear()
            self.status.hide()
            try:
                self.address_generator.generate()
            except Exception:
                self.show_error('地址產生失敗，請稍後重試。')
                return
            return
        if task == "hierarchy":
            if not self.levels.hasAcceptableInput():
                self.show_error("請輸入 1～20 的下級層數（不含最上級）。", (self.levels,))
                return
            count = int(self.levels.text()) + 1
        elif task != "deposit_existing":
            if not self.count.hasAcceptableInput():
                self.show_error('請輸入 1～1000 的整數托管筆數。' if task == 'custody' else "請輸入 1～1000 的整數註冊數量。", (self.count,))
                return
            count = int(self.count.text())
        else:
            count = 1
        if self.project.currentData() != 'stock' and (task in ("deposit_existing", "deposit_new") or (task == "hierarchy" and self.amount.text().strip())):
            try:
                parse_amount(self.amount.text())
            except ValueError as exc:
                self.show_error(str(exc), (self.amount,))
                return
            if task == "deposit_existing":
                if not self.account.text().strip() or not self.password.text():
                    missing = tuple(field for field in (self.account, self.password) if not field.text().strip())
                    self.show_error("請輸入登入帳號與密碼。", missing)
                    return
                if self.mode.currentData() == "phone" and not self.country_code.hasAcceptableInput():
                    self.show_error("請輸入有效的手機國碼，例如 1。", (self.country_code,))
                    return
        if self.process:
            self.process.deleteLater()
        self.table.setRowCount(0)
        self.log.clear()
        self.buffer = b""
        self.completed = False
        self.success = self.failed = 0
        self.result_path = None
        self.batch_total = count
        self.progress.setRange(0, 0)
        self.progress.setValue(0)
        self.status.setText(f"準備 {self.env.currentText()} 執行環境…")
        if task == 'custody':
            self.status.setText('註冊與更新登入資訊中')
        process = QProcess(self)
        self.process = process
        process.setWorkingDirectory(str(ROOT))
        process.readyReadStandardOutput.connect(self.read_output)
        process.readyReadStandardError.connect(self.read_errors)
        process.finished.connect(self.finished)
        process.errorOccurred.connect(self.process_error)
        if task == 'custody':
            args = ['-u', str(ROOT / 'custody_worker.py')]
            payload = dict(source='new', env=self.env.currentData(), mode=self.mode.currentData(), count=count)
            data = (json.dumps(payload, ensure_ascii=False) + '\n').encode()
            process.started.connect(lambda: process.write(data))
        elif self.project.currentData() == 'stock':
            args = ['-u', str(ROOT / 'stock_worker.py'), '--env', self.env.currentData(), '--mode', self.mode.currentData()]
            args += ['--levels', self.levels.text()] if task == 'hierarchy' else ['--count', str(count)]
        elif task == "register":
            args = ["-u", str(ROOT / "worker.py"), "--env", self.env.currentData(), "--mode", self.mode.currentData(), "--count", str(count)]
        elif task == "hierarchy":
            args = ["-u", str(ROOT / "hierarchy_worker.py"), "--env", self.env.currentData(), "--mode", self.mode.currentData(), "--levels", self.levels.text()]
            if self.amount.text().strip():
                args += ["--amount", self.amount.text().strip()]
        else:
            args = ["-u", str(ROOT / "deposit_worker.py")]
            payload = {"task": task, "env": self.env.currentData(), "mode": self.mode.currentData(),
                       "account": self.account.text().strip(), "password": self.password.text(),
                       "country_code": self.country_code.text(), "amount": self.amount.text().strip(), "count": count}
            # Credentials travel through stdin, never process arguments.
            data = (json.dumps(payload, ensure_ascii=False) + "\n").encode()
            process.started.connect(lambda: process.write(data))
        self.started_at = time.perf_counter()
        self.elapsed_reported = False
        self.busy(True)
        process.start(sys.executable, worker_arguments(args))

    def read_output(self):
        self.buffer += bytes(self.process.readAllStandardOutput())
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            try:
                self.handle_event(json.loads(line))
            except (ValueError, KeyError, TypeError):
                self.log.appendPlainText("收到非預期的工作程序訊息。")

    def read_errors(self):
        # Raw subprocess stderr may contain credentials/requests; keep it out of the UI.
        self.process.readAllStandardError()

    def enter_stock_captcha(self, event):
        dialog = QDialog(self)
        dialog.setWindowTitle('股票後台驗證碼')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('OCR 未能登入，請輸入圖片中的四位數字：'))
        picture = QLabel()
        pixmap = QPixmap()
        try:
            valid = pixmap.loadFromData(base64.b64decode(event['image'], validate=True))
        except (ValueError, TypeError):
            valid = False
        if not valid:
            self.log.appendPlainText('驗證碼圖片無法顯示，已停止。')
            self.stop_batch()
            return
        picture.setPixmap(pixmap.scaledToWidth(260, Qt.TransformationMode.SmoothTransformation))
        picture.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(picture)
        digits = QLineEdit()
        digits.setPlaceholderText('4 位數字')
        digits.setMaxLength(4)
        digits.setValidator(QRegularExpressionValidator(QRegularExpression('[0-9]{4}'), digits))
        layout.addWidget(digits)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        digits.textChanged.connect(lambda: buttons.button(QDialogButtonBox.StandardButton.Ok).setEnabled(digits.hasAcceptableInput()))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if self.process and self.process.state() == QProcess.ProcessState.Running:
            response = dict(type='captcha_response', request_id=event['request_id'], value=digits.text() if accepted else None)
            self.process.write((json.dumps(response) + '\n').encode())
            if not accepted:
                self.stop_batch()

    def handle_event(self, event):
        kind = event["type"]
        if kind == 'captcha':
            self.enter_stock_captcha(event)
        elif kind == "file":
            self.result_path = Path(event["path"])
            if not event.get('quiet'):
                self.log.appendPlainText(f"結果檔：{self.result_path}")
        elif kind == "current":
            self.status.setText(f"註冊中 {event['index']} / {event['total']} · 成功 {self.success} · 待確認 {self.failed}")
        elif kind == "progress":
            if event.get('phase') == 'prepare':
                prepared = event['phase_completed']
                phase_total = event['phase_total']
                units = event.get('phase_steps_done', prepared)
                maximum = event.get('phase_steps_total', phase_total)
                self.progress.advance(units, maximum if units else 0, '登入資訊準備：%p%', phase='prepare')
                state = '停止派送，等待執行中工作' if event['stopping'] else event['stage']
                self.status.setText(f"{state} · 完成 {prepared} / {phase_total}")
                return
            maximum = 0 if not event['completed'] and event['active'] else event['total']
            self.progress.advance(event['completed'], maximum, phase='work')
            state = "停止派送，等待執行中工作" if event["stopping"] else event.get("stage") or ("建立上下級帳號中" if self.task.currentData() == "hierarchy" else ("註冊中" if self.task.currentData() == "register" else "充值驗證中"))
            self.status.setText(f"{state} · 完成 {event['completed']} / {event['total']} · 成功 {event['success']} · 待確認 {event['failed']}")
        elif kind == "result":
            row = self.table.rowCount()
            if 'depth' in event:
                depth = int(event['depth'])
                for position in range(self.table.rowCount()):
                    existing_depth = self.table.item(position, 0).data(Qt.ItemDataRole.UserRole)
                    if existing_depth is not None and int(existing_depth) > depth:
                        row = position
                        break
            self.table.insertRow(row)
            for col, key in enumerate(("index", "member_id", "account", "password", "status", "message")):
                value = row + 1 if key == "index" else event.get(key, "")
                detail = str(value)
                if key == "message":
                    value = brief_result(event)
                if key == 'account' and event.get('project') == '股票' and event.get('backend_account'):
                    value = event['backend_account']
                elif key == "account" and value and event.get("country_code"):
                    value = f"+{event['country_code']} {value}"
                item = QTableWidgetItem(str(value))
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setToolTip(detail if key == "message" else str(value))
                if col == 0 and 'depth' in event:
                    item.setData(Qt.ItemDataRole.UserRole, int(event['depth']))
                self.table.setItem(row, col, item)
            for position in range(self.table.rowCount()):
                self.table.item(position, 0).setText(str(position + 1))
                self.table.item(position, 0).setToolTip(str(position + 1))
            self.table.scrollToBottom()
            self.success += event["status"] == "成功"
            self.failed += event["status"] != "成功"
        elif kind in ("log", "error"):
            self.log.appendPlainText(event["message"])
            if kind == "error":
                self.show_error("執行失敗，請查看訊息並確認環境設定。")
                self.completed = True
                self.finish_timing(event.get("elapsed_seconds"))
        elif kind == "done":
            self.set_flag(self.status, 'working', False)
            self.progress.setRange(0, event['total'])
            self.progress.setValue(event['success'] + event['failed'])
            self.progress.setFormat('%p%')
            self.completed = True
            state = "已停止" if event["stopped"] else ("遇到錯誤，批次已停止" if event["failed"] else "已完成")
            remaining = event["total"] - event["success"] - event["failed"]
            self.status.setText(f"{state} · 成功 {event['success']} · 待確認 {event['failed']} · 未執行 {remaining}")
            self.set_flag(self.status, "error", bool(event["failed"]))
            self.finish_timing(event.get("elapsed_seconds"))
            if event.get("root_account") and event.get("root_member_id"):
                self.table.scrollToTop()
                account = event["root_account"]
                if event.get("root_country_code"):
                    account = f"+{event['root_country_code']} {account}"
                summary = f"最上級帳號：{account} · ID : {event['root_member_id']}"
                self.status.setText(self.status.text() + "\n" + summary)
                self.log.appendPlainText(summary)

    def finish_timing(self, elapsed=None):
        if self.progress.maximum() == 0:
            self.progress.setRange(0, getattr(self, 'batch_total', 1))
            self.progress.setValue(self.success + self.failed)
            self.progress.setFormat('%p%')
        if self.elapsed_reported:
            return
        if elapsed is None:
            elapsed = time.perf_counter() - self.started_at if self.started_at is not None else 0
        self.elapsed_reported = True
        summary = f"執行 {float(elapsed):.2f} 秒"
        self.status.setText(self.status.text() + " · " + summary)
        if self.task.currentData() != 'custody':
            self.log.appendPlainText(summary)

    def process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.show_error("無法啟動工作程序，請確認 Python 安裝。")
            self.finish_timing()
            self.busy(False)

    def finished(self, *_):
        self.read_output()
        if not self.completed:
            self.show_error("工作程序意外結束，請檢查結果檔；最後一筆可能需要確認。")
            self.finish_timing()
        self.busy(False)

    def stop_batch(self):
        if self.process and self.process.state() == QProcess.ProcessState.Running:
            self.process.write(b"stop\n")
            self.stop.setEnabled(False)
            self.status.setText("停止請求已送出，等待執行中的工作完成…")

    def show_results(self):
        folder = results_directory(ROOT)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))

    def show_settings(self):
        ensure_user_settings()
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(ROOT)))

    def closeEvent(self, event):
        if self.process and self.process.state() != QProcess.ProcessState.NotRunning:
            self.stop_batch()
            self.log.appendPlainText("正在等待執行中的工作完成；批次停止後即可關閉視窗。")
            event.ignore()
        else:
            if self.updater.prepare_close():
                event.accept()
            else:
                event.ignore()


if __name__ == "__main__":
    ensure_user_settings()
    if len(sys.argv) >= 3 and sys.argv[1] == '--worker':
        import os
        import runpy
        module = sys.argv[2]
        if module not in ('worker', 'deposit_worker', 'hierarchy_worker', 'stock_worker', 'custody_worker'):
            raise SystemExit('不支援的工作程序')
        # Finder launches have no terminal; QProcess still provides pipe FDs.
        if sys.stdin is None:
            sys.stdin = os.fdopen(0, 'r', closefd=False)
        if sys.stdout is None:
            sys.stdout = os.fdopen(1, 'w', buffering=1, closefd=False)
        if sys.stderr is None:
            sys.stderr = os.fdopen(2, 'w', buffering=1, closefd=False)
        sys.argv = [module, *sys.argv[3:]]
        runpy.run_module(module, run_name='__main__')
    else:
        app = QApplication(sys.argv)
        app.setWindowIcon(QIcon(str(RESOURCE_ROOT / 'tool_icon.jpeg')))
        window = Window()
        window.show()
        if len(sys.argv) >= 3 and sys.argv[1] == '--update-ack':
            from mini_core.auto_update import acknowledge_launch
            ack_path = sys.argv[2]
            window.start.setEnabled(False)
            def confirm_update_launch():
                if acknowledge_launch(ack_path, APP_VERSION):
                    window.start.setEnabled(True)
                else:
                    window.log.appendPlainText('無法確認更新完成，正在恢復舊版。')
                    window.close()
            QTimer.singleShot(500, confirm_update_launch)
        window.updater.schedule()
        sys.exit(app.exec())
