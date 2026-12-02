"""新建单词本对话框：输入名称，可选「生词本 / 词汇库」属性。

- 生词本（默认）：可自由增删单词；
- 词汇库：锁定，既不能加入新词，也不能移出已有单词，适合归档长期保留的词。

词汇库不能右键新建：调用方传 ``allow_kind_change=False`` 时只显示名称输入框，
固定建生词本。对话框被主窗口 ★ 下拉与单词本窗口共用，返回 (name, kind)。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QRadioButton, QVBoxLayout,
)

from ..core.database import GROUP_KIND_LIBRARY, GROUP_KIND_VOCAB
from ..i18n import _
from . import theme as _theme

_QSS_LIGHT = """
QRadioButton { color:#374151; font-size:13px; padding:2px 0; }
QLabel#gd_hint { color:#6b7280; font-size:12px; padding:2px 0 6px 0; }
QLineEdit#gd_name { border:1px solid #d1d5db; border-radius:5px; padding:5px 7px;
                    background:#fff; color:#111827; font-size:13px; }
"""
_QSS_DARK = """
QRadioButton { color:#d4d4d4; font-size:13px; padding:2px 0; }
QLabel#gd_hint { color:#9ca3af; font-size:12px; padding:2px 0 6px 0; }
QLineEdit#gd_name { border:1px solid #52525b; border-radius:5px; padding:5px 7px;
                    background:#252526; color:#e5e7eb; font-size:13px; }
"""


class NewGroupDialog(QDialog):
    """``exec()`` 后：``result()==Accepted`` 时读 ``name`` 与 ``kind``。"""

    def __init__(self, config=None, theme_manager=None, parent=None,
                 name: str = "", kind: str = GROUP_KIND_VOCAB,
                 allow_kind_change: bool = True):
        super().__init__(parent)
        self._config = config
        self._theme_manager = theme_manager
        self._allow_kind_change = allow_kind_change
        self.name = (name or "").strip()
        # 固定生词本时忽略传入的 kind，避免调用方误建出锁定的词汇库
        self.kind = (GROUP_KIND_VOCAB if not allow_kind_change
                     else (kind if kind == GROUP_KIND_LIBRARY
                           else GROUP_KIND_VOCAB))

        self.setWindowTitle(_("新建单词本") if allow_kind_change
                            else _("新建生词本"))
        self.resize(360, 190 if allow_kind_change else 130)
        self._build_ui()
        self._apply_qss()
        if self._theme_manager is not None:
            self._theme_manager.theme_changed.connect(self._apply_qss)

    def _apply_qss(self, mode=None):
        if mode is None:
            if self._theme_manager is not None:
                mode = self._theme_manager.mode
            elif self._config is not None:
                mode = _theme.resolve_theme(str(self._config["theme"]))
            else:
                mode = "light"
        self.setStyleSheet(_QSS_DARK if mode == "dark" else _QSS_LIGHT)

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(8)

        layout.addWidget(QLabel(_("单词本名称：")))
        self._name_edit = QLineEdit(objectName="gd_name")
        self._name_edit.setText(self.name)
        self._name_edit.setPlaceholderText(_("输入分组名称"))
        self._name_edit.returnPressed.connect(self.accept)
        layout.addWidget(self._name_edit)

        if self._allow_kind_change:
            layout.addWidget(QLabel(
                _("单词本属性："), objectName="gd_hint"))
            self._rb_vocab = QRadioButton(_("生词本（可删除单词）"))
            self._rb_vocab.setChecked(self.kind == GROUP_KIND_VOCAB)
            self._rb_library = QRadioButton(_("词汇库（锁定，不可增删）"))
            self._rb_library.setChecked(self.kind == GROUP_KIND_LIBRARY)
            radio_group = QButtonGroup(self)
            radio_group.addButton(self._rb_vocab)
            radio_group.addButton(self._rb_library)
            layout.addWidget(self._rb_vocab)
            layout.addWidget(self._rb_library)

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText(_("确定"))
        box.button(QDialogButtonBox.StandardButton.Cancel).setText(_("取消"))
        box.accepted.connect(self._on_accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def _on_accept(self):
        self.name = (self._name_edit.text() or "").strip()
        if self._allow_kind_change:
            self.kind = (GROUP_KIND_LIBRARY if self._rb_library.isChecked()
                         else GROUP_KIND_VOCAB)
        if not self.name:
            self._name_edit.setFocus()
            return
        self.accept()

    @staticmethod
    def prompt(parent=None, config=None, theme_manager=None,
               name: str = "", kind: str = GROUP_KIND_VOCAB,
               allow_kind_change: bool = True):
        """弹窗；接受返回 ``(name, kind)``，取消返回 ``None``。

        供两处新建入口复用：主窗口 ★ 下拉（无 theme_manager 时也能正常用）
        与单词本窗口。``allow_kind_change=False`` 只建生词本（右键新建入口）。
        写成静态方法便于测试替换。
        """
        dlg = NewGroupDialog(config=config, theme_manager=theme_manager,
                             parent=parent, name=name, kind=kind,
                             allow_kind_change=allow_kind_change)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.name, dlg.kind
