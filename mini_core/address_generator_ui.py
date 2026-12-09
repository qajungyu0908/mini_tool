"""Shared offline withdrawal address generator panel."""
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from .withdrawal_addresses import ADDRESS_GROUPS, generate_addresses


class AddressGeneratorWidget(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        note = QLabel('相同地址格式合併為一組，每次各產生一串。\n僅供格式測試，不含私鑰，不代表鏈上已啟用，請勿用於實際收款。')
        note.setWordWrap(True)
        layout.addWidget(note)
        self.fields, self.copy_buttons = {}, {}
        for group in ADDRESS_GROUPS:
            label = QLabel(group.label)
            label.setWordWrap(True)
            layout.addWidget(label)
            row = QHBoxLayout()
            field = QLineEdit()
            field.setReadOnly(True)
            field.setPlaceholderText('按「產生地址」取得測試地址')
            button = QPushButton('複製')
            button.setEnabled(False)
            button.clicked.connect(lambda _checked=False, key=group.key: self.copy_address(key))
            row.addWidget(field, 1)
            row.addWidget(button)
            layout.addLayout(row)
            self.fields[group.key], self.copy_buttons[group.key] = field, button
        actions = QHBoxLayout()
        self.actions = actions
        self.copy_all = QPushButton('複製全部')
        self.copy_all.setEnabled(False)
        self.copy_all.clicked.connect(self.copy_addresses)
        self.notice = QLabel('')
        self.notice.setStyleSheet('color: #2563eb;')
        actions.addWidget(self.copy_all)
        actions.addWidget(self.notice)
        actions.addStretch()
        layout.addLayout(actions)

    def generate(self):
        # Generate all values first, so a failure cannot leave a partial new set.
        values = generate_addresses()
        for key, address in values.items():
            self.fields[key].setText(address)
            self.fields[key].setCursorPosition(0)
            self.fields[key].setToolTip(address)
            self.copy_buttons[key].setEnabled(True)
        self.copy_all.setEnabled(True)
        self.notice.clear()

    def copy_address(self, key):
        value = self.fields[key].text()
        if value:
            QApplication.clipboard().setText(value)
            self.notice.setText('已複製地址')

    def copy_addresses(self):
        if all(field.text() for field in self.fields.values()):
            QApplication.clipboard().setText('\n\n'.join(
                f'{group.label}\n{self.fields[group.key].text()}' for group in ADDRESS_GROUPS))
            self.notice.setText('已複製全部地址')
