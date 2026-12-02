"""导入目标选择对话框：选导入到哪个单词本，或新建一个。

纯词表（txt / 无归属 CSV）导入时弹出，取代挂在导入按钮下方的临时菜单：
- 列出全部现有单词本（生词本 + 词汇库），导入是写入词汇库的正当入口；
- 末尾「新建单词本…」展开名称输入与属性选择，名称预填「文件名去扩展名」
  且可编辑，属性可选生词本 / 词汇库。

新建后由调用方真正落库（对话框只收集选择，保持数据与 UI 解耦、便于测试）。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
    QLineEdit, QSizePolicy, QRadioButton, QVBoxLayout, QWidget,
)

from ..core.database import GROUP_KIND_LIBRARY, GROUP_KIND_VOCAB
from ..i18n import _
from . import theme as _theme

# 目标下拉里每项存 (group_id, kind)；新建项 id 为 0，kind 取当前单选值。
_NEW_GROUP_ID = 0


def name_without_extension(filename: str) -> str:
    """`中考词汇.txt` → `中考词汇`，`词汇.v2.csv` → `词汇.v2`。

    与 Android WordbookBackup.nameWithoutExtension 同规则：点号在开头
    （`.gitignore` 这类隐藏文件）时不截，避免得到空名。
    """
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    dot = name.rfind(".")
    return name[:dot] if dot > 0 else name


class ImportTargetDialog(QDialog):
    """``exec()`` 后接受时用 ``target()`` 取 (group_id, name, kind)。"""

    def __init__(self, groups, default_name: str = "", count: int = 0,
                 config=None, theme_manager=None, parent=None):
        super().__init__(parent)
        self._groups = list(groups or [])
        self._config = config
        self._theme_manager = theme_manager
        self._default_name = (default_name or "").strip()

        self.setWindowTitle(_("导入到单词本"))
        self.resize(380, 210)
        # 高度交给布局按内容算：固定 210 时提示 label 被垂直拉伸到 120px
        # （sizeHint 只有 18px），上下留出一大片空白（用户截图实测）。
        # resize 保留作为初始宽度，show 时 Qt 用 sizeHint 收紧高度。
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Minimum)
        self._build_ui(count)
        # 按内容收紧高度：隐藏「新建」表单后内容只需要一行提示 + 下拉 + 按钮，
        # 固定 210 会把提示 label 垂直拉高、留下大片空白。
        self.resize(self.width(), self.sizeHint().height())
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

    def _build_ui(self, count):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 14, 14, 12)
        layout.setSpacing(8)

        label = _("导入 {} 个词汇到：").format(count) if count else _("导入到：")
        hint = QLabel(label)
        hint.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Fixed)
        layout.addWidget(hint)

        self._combo = QComboBox(objectName="id_combo")
        for g in self._groups:
            kind_text = (_("词汇库") if g.kind == GROUP_KIND_LIBRARY
                         else _("生词本"))
            self._combo.addItem(
                _("{}（{}）").format(g.name, kind_text), (g.id, g.kind))
        self._combo.addItem(_("新建单词本…"), (_NEW_GROUP_ID, None))
        self._combo.currentIndexChanged.connect(self._on_target_changed)
        layout.addWidget(self._combo)

        # 新建表单：选中「新建单词本…」才显形，名称预填文件名、可编辑
        self._new_box = QWidget(objectName="id_new_box")
        new_layout = QVBoxLayout(self._new_box)
        new_layout.setContentsMargins(0, 2, 0, 0)
        new_layout.setSpacing(6)
        new_layout.addWidget(QLabel(_("单词本名称："), objectName="id_hint"))
        self._name_edit = QLineEdit(objectName="id_name")
        self._name_edit.setText(self._default_name)
        self._name_edit.setPlaceholderText(_("输入单词本名称"))
        self._name_edit.returnPressed.connect(self.accept)
        new_layout.addWidget(self._name_edit)

        kind_row = QHBoxLayout()
        kind_row.setSpacing(16)
        self._rb_vocab = QRadioButton(_("生词本（可增删）"))
        self._rb_vocab.setChecked(True)
        self._rb_library = QRadioButton(_("词汇库（锁定）"))
        group = QButtonGroup(self)
        group.addButton(self._rb_vocab)
        group.addButton(self._rb_library)
        kind_row.addWidget(self._rb_vocab)
        kind_row.addWidget(self._rb_library)
        kind_row.addStretch(1)
        new_layout.addLayout(kind_row)
        layout.addWidget(self._new_box)
        self._on_target_changed()

        box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        box.button(QDialogButtonBox.StandardButton.Ok).setText(_("确定"))
        box.button(QDialogButtonBox.StandardButton.Cancel).setText(_("取消"))
        box.accepted.connect(self._on_accept)
        box.rejected.connect(self.reject)
        layout.addWidget(box)

    def _on_target_changed(self):
        is_new = self._combo.currentData()[0] == _NEW_GROUP_ID
        self._new_box.setVisible(is_new)
        # 展开 / 收起新建表单后按内容重算高度，避免空的空白区。
        self.resize(self.width(), self.sizeHint().height())
        if is_new:
            self._name_edit.setFocus()
            self._name_edit.selectAll()

    def _on_accept(self):
        if self._combo.currentData()[0] != _NEW_GROUP_ID:
            self.accept()
            return
        if not self._name_edit.text().strip():
            self._name_edit.setFocus()
            return
        self.accept()

    def target(self):
        """返回 (group_id, name, kind)；group_id=0 表示新建，name 为新建名。"""
        gid, kind = self._combo.currentData()
        if gid != _NEW_GROUP_ID:
            return gid, "", (kind or GROUP_KIND_VOCAB)
        kind = (GROUP_KIND_LIBRARY if self._rb_library.isChecked()
                else GROUP_KIND_VOCAB)
        return _NEW_GROUP_ID, self._name_edit.text().strip(), kind

    @staticmethod
    def prompt(parent=None, groups=(), default_name: str = "", count: int = 0,
               config=None, theme_manager=None):
        """弹窗；接受返回 ``(group_id, name, kind)``，取消返回 ``None``。"""
        dlg = ImportTargetDialog(
            groups=groups, default_name=default_name, count=count,
            config=config, theme_manager=theme_manager, parent=parent)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.target()


_QSS_LIGHT = """
QLabel#id_hint { color:#6b7280; font-size:12px; padding:2px 0; }
QLineEdit#id_name { border:1px solid #d1d5db; border-radius:5px; padding:5px 7px;
                    background:#fff; color:#111827; font-size:13px; }
QRadioButton { color:#374151; font-size:13px; padding:2px 0; }
"""
_QSS_DARK = """
QLabel#id_hint { color:#9ca3af; font-size:12px; padding:2px 0; }
QLineEdit#id_name { border:1px solid #52525b; border-radius:5px; padding:5px 7px;
                    background:#252526; color:#e5e7eb; font-size:13px; }
QRadioButton { color:#d4d4d4; font-size:13px; padding:2px 0; }
"""
