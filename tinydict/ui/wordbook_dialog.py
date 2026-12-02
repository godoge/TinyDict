"""生词本窗口：生词本 / 词汇库两个 tab + 单词本管理 + 生词列表。

左栏顶部用 tab 区分「生词本」与「词汇库」：每个 tab 只列出对应属性的
单词本（含「全部」虚拟项），顶部搜索与右侧词表也跟着过滤，不会把词汇库
的词混进生词本视图。单词本为标签式多归属：一个生词可以同时出现在多个里。

右键菜单接管新建 / 重命名 / 删除 / 切换属性 / 排序：生词本 tab 只能新建
生词本；词汇库不能右键新建，只能导入备份或把生词本切换为词汇库得到。

没有「未分组」：每个生词至少属于一个分组。把词移出最后一个分组时，
它会自动归入「默认生词本」；删除单词本则直接删掉其中的词，不再兜底归入。
"""

import os
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton,
    QSizePolicy, QSplitter, QTabBar, QVBoxLayout, QWidget,
)

from ..core import wordbook_io as _io
from ..core.wordbook import (
    ALL_GROUPS, DEFAULT_GROUP_ID, GROUP_KIND_LIBRARY, GROUP_KIND_VOCAB,
    WordBook,
)
from ..i18n import _
from . import icons as _icons
from . import theme as _theme
from .export_dialog import ExportOptionsDialog
from .group_dialog import NewGroupDialog
from .import_dialog import ImportTargetDialog, name_without_extension

#: 导入的文件类型过滤器。
_IMPORT_FILTER = ("生词文件 (*.txt *.csv *.json);;CSV 表格 (*.csv);;"
                  "纯文本 (*.txt);;JSON 备份 (*.json);;所有文件 (*.*)")


def _export_filter(ext: str) -> str:
    """保存对话框只给所选格式一种过滤器。

    格式已经在导出选项对话框里选定了，这里再摆三个过滤器只会让两处选择
    打架；写成函数而不是模块级常量，语言切换后才会用上新译文。
    """
    if ext == "txt":
        return _("纯文本（每行一个词） (*.txt)")
    if ext == "json":
        return _("JSON 完整备份（含单词本结构） (*.json)")
    return _("CSV 表格（含单词本与各单词本收藏时间） (*.csv)")

#: 分组项的「名称」（不带计数后缀）存在 UserRole+1，便于跨语言正确取分组名。
_NAME_ROLE = Qt.ItemDataRole.UserRole + 1
#: 分组属性（vocab / library）存在 UserRole+2，换肤时据此重画图标。
_KIND_ROLE = Qt.ItemDataRole.UserRole + 2
#: 单词本自己的颜色（BOOK_COLORS 之一）存在 UserRole+3，图标与胶囊同色。
_COLOR_ROLE = Qt.ItemDataRole.UserRole + 3
#: 左栏 tab 下标：生词本 / 词汇库。属性决定显示哪个列表。
_TAB_VOCAB = 0
_TAB_LIBRARY = 1
#: 左栏硬下限：两个 tab 的 sizeHint 约 196px，留一点边距。低于此值
#: QTabBar 就会出现左右滚动箭头、且「词汇库」被裁掉。
_MIN_LEFT_WIDTH = 210
#: 单词本对话框整体下限：左栏下限 + 右侧搜索框/词表可用宽度。
_MIN_DIALOG_WIDTH = 700


class WordbookDialog(QDialog):
    lookupRequested = Signal(str)
    groupsChanged = Signal()      # 分组增删改序，主窗口据此刷新顶栏下拉框
    wordsChanged = Signal()       # 生词增删，主窗口据此刷新 ★ 状态

    def __init__(self, wordbook: WordBook, config=None,
                 theme_manager=None, parent=None):
        super().__init__(parent)
        self._wordbook = wordbook
        self._config = config
        self._theme_manager = theme_manager
        self._current_group = ALL_GROUPS
        self._note = ""           # 操作反馈（显示在计数行末尾，切换分组时清空）

        self.setWindowTitle(_("单词本"))
        self.resize(780, 540)
        # 窗口不能窄到把左栏 tab 挤没：两个 tab 的 sizeHint 约 196px，
        # 左栏还要留列表余量，右栏搜索框/词表至少 400px 才可用。
        # 这样无论导入后 splitter 怎么重新分配，都不会出现 tab 滚动箭头。
        self.setMinimumWidth(_MIN_DIALOG_WIDTH)
        self._apply_qss()

        self._build_ui()
        self.refresh()

        # 主题变化时自动刷新（生词本窗口可能在主题切换时已经打开）
        if self._theme_manager is not None:
            self._theme_manager.theme_changed.connect(self._apply_qss)

    def _on_splitter_moved(self, pos, index):  # noqa: ARG002
        """分隔条被拖动后立即纠正：左栏不允许小于 tab 完整显示所需宽度。"""
        # 用 0 延迟回调，避免在 splitterMoved 信号里直接 setSizes 引发递归。
        QTimer.singleShot(0, self._enforce_min_left)

    def _enforce_min_left(self):
        """把左栏宽度夹到下限；已在范围内则什么都不做。"""
        sizes = self._splitter.sizes()
        if len(sizes) < 2 or sizes[0] >= _MIN_LEFT_WIDTH:
            return
        total = sizes[0] + sizes[1]
        self._splitter.blockSignals(True)
        self._splitter.setSizes([_MIN_LEFT_WIDTH,
                                 max(0, total - _MIN_LEFT_WIDTH)])
        self._splitter.blockSignals(False)

    def resizeEvent(self, event):
        """窗口缩放后再查一次：有些 Qt 版本会在 resize 时压缩左栏。"""
        super().resizeEvent(event)
        if hasattr(self, "_splitter"):
            QTimer.singleShot(0, self._enforce_min_left)
            QTimer.singleShot(0, self._elide_count_label)

    def _current_mode(self) -> str:
        if self._theme_manager is not None:
            return self._theme_manager.mode
        if self._config is not None:
            return _theme.resolve_theme(str(self._config["theme"]))
        return "light"

    def _current_kind(self) -> str:
        """当前 tab 对应的单词本属性。"""
        return (GROUP_KIND_LIBRARY
                if self._mode_tabs.currentIndex() == _TAB_LIBRARY
                else GROUP_KIND_VOCAB)

    def _set_mode(self, kind: str) -> bool:
        """切到属性对应的 tab，返回是否真的切换了。

        屏蔽信号：打开窗口定位到某分组、或切换分组属性时要保留当前分组，
        只有用户自己点 tab 才走 _on_mode_changed 重置到「全部」。
        """
        idx = _TAB_LIBRARY if kind == GROUP_KIND_LIBRARY else _TAB_VOCAB
        if self._mode_tabs.currentIndex() == idx:
            return False
        self._mode_tabs.blockSignals(True)
        self._mode_tabs.setCurrentIndex(idx)
        self._mode_tabs.blockSignals(False)
        return True

    def _on_mode_changed(self, index):  # noqa: ARG002
        """用户切 tab：默认看「全部」，并清掉上一个 tab 的搜索词。"""
        self._current_group = ALL_GROUPS
        self._note = ""
        self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(False)
        self.refresh()

    def _apply_qss(self, mode=None):
        """根据当前主题设置生词本对话框的 QSS 与分组图标。"""
        mode = mode or self._current_mode()
        self.setStyleSheet(_theme.wb_qss(mode))
        # __init__ 里先套 QSS 再建界面；此时还没有列表可刷新。
        if hasattr(self, "_group_list"):
            self._refresh_group_icons(mode)

    def _refresh_group_icons(self, mode=None):
        """重画左栏图标：本子自己的颜色圆底 + 白色书本（跟 Android 一致）。"""
        mode = mode or self._current_mode()
        for i in range(self._group_list.count()):
            item = self._group_list.item(i)
            kind = item.data(_KIND_ROLE) or ""
            if not kind:
                continue
            is_library = kind == GROUP_KIND_LIBRARY
            # 老库没有颜色时退回按属性给色，不出现黑色圆底
            hex_color = (item.data(_COLOR_ROLE)
                         or _theme.group_kind_color(is_library, mode))
            item.setIcon(_icons.group_kind_icon(
                is_library, QColor(hex_color), size=16))
            item.setToolTip(_(
                "词汇库：已锁定，不能加入或移出单词")
                if is_library else _("生词本：可自由增删单词"))

    # ------------------------------------------------------------------ 界面
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # ---- 左：生词本 / 词汇库 tab + 单词本栏
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)
        # 两种属性分开显示：词汇库是锁定的归档，不该和日常生词本混在一列。
        # 用 QTabBar 而不是 QTabWidget，列表控件复用同一个，切换时重填即可。
        self._mode_tabs = QTabBar(objectName="wb_mode_tabs")
        # 关键：两个 tab 必须始终完整可见。QTabBar 默认在宽度不足时画左右
        # 滚动箭头（实测左栏压到 123px 就出现），既不美观也会让「词汇库」
        # 被遮住。关掉滚动按钮，并给 tab 栏和左栏各自硬下限。
        self._mode_tabs.setUsesScrollButtons(False)
        self._mode_tabs.setMinimumWidth(_MIN_LEFT_WIDTH - 14)
        self._mode_tabs.addTab(_("生词本"))
        self._mode_tabs.addTab(_("词汇库"))
        self._mode_tabs.setCurrentIndex(_TAB_VOCAB)
        self._mode_tabs.currentChanged.connect(self._on_mode_changed)
        lv.addWidget(self._mode_tabs)
        left.setMinimumWidth(_MIN_LEFT_WIDTH)

        hint = QLabel(_("单词本（右键管理）"), objectName="wb_title")
        hint.setToolTip(_(
            "在单词本上点鼠标右键：新建 / 重命名 / 删除 / 切换属性 / 上移下移。"
            "生词本可右键新建生词本；词汇库不能右键新建，"
            "请导入备份或把生词本切换为词汇库。"))
        lv.addWidget(hint)

        self._group_list = QListWidget(objectName="wb_group_list")
        self._group_list.currentItemChanged.connect(self._on_group_changed)
        self._group_list.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self._group_list.customContextMenuRequested.connect(self._group_menu)
        lv.addWidget(self._group_list, stretch=1)
        # 分组栏不再摆一排按钮：新建 / 重命名 / 删除 / 属性切换 / 排序
        # 全部收进右键菜单，左栏只留干净的列表。菜单构造见 _build_group_menu。

        splitter.addWidget(left)

        # ---- 右：生词列表
        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(0, 0, 0, 0)
        rv.setSpacing(6)

        self._search = QLineEdit(objectName="wb_search")
        self._search.setPlaceholderText(_("搜索当前单词本的生词…"))
        self._search.setClearButtonEnabled(True)
        self._search.setToolTip(_(
            "只显示包含这段文字的生词（不区分大小写）。"
            "要搜整个生词本，请先在左侧选择「全部」。"))
        self._search.textChanged.connect(self._refresh_words)
        self._search.returnPressed.connect(self._lookup_first)
        rv.addWidget(self._search)

        self._count_label = QLabel(objectName="wb_count")
        # 导入反馈会把这行拉到几百像素宽；QLabel 默认 Preferred 策略会把
        # 它的 sizeHint 计入右栏 minimumSizeHint，窗口不够宽时 splitter
        # 反过来压缩左栏，导致 tab 被裁掉（用户截图实测）。设 Ignored 让它
        # 不参与宽度计算，文字超出时手动 elide 加省略号。
        self._count_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        rv.addWidget(self._count_label)

        self._word_list = QListWidget(objectName="wb_word_list")
        self._word_list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        self._word_list.itemDoubleClicked.connect(self._on_double_clicked)
        self._word_list.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self._word_list.customContextMenuRequested.connect(self._word_menu)
        rv.addWidget(self._word_list, stretch=1)

        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        # 左栏不可折叠：即便用户把分隔条一路拖到最左，也保留完整 tab
        # （left.setMinimumWidth 提供硬下限，这里再禁止折叠双保险）。
        splitter.setCollapsible(0, False)
        splitter.setSizes([220, 520])
        # splitter 的 minimumWidth 在鼠标快速拖拽 / 窗口缩放的某些时序下
        # 会被绕过（用户截图里左栏被压到 60px）。用 splitterMoved 信号做
        # 第二道闸门：任何一次改动后都把左栏 clamp 回下限，异步执行避免
        # 在信号回调里改 sizes 造成递归。
        self._splitter = splitter
        splitter.splitterMoved.connect(self._on_splitter_moved)
        layout.addWidget(splitter, stretch=1)

        # ---- 底部操作
        # 「加入到生词本 / 从本单词本移除」已收进词表右键菜单：它们的作用对象
        # 是列表里选中的词，放在底部按钮区会让菜单弹在错误的位置、层级也
        # 不对（用户要先在列表里选词，再去底部找按钮）。
        # 「彻底删除 / 清空本分组」整组移除：想去掉词用「从本单词本移除」，
        # 想删掉整组用分组右键菜单的「删除单词本」，不必再占一排危险按钮。
        btns = QHBoxLayout()
        # 导入 / 导出是「文件级」操作，和左边的增删分开、靠右放
        btns.addStretch(1)
        self._btn_import = QPushButton(_("导入…"))
        self._btn_import.setToolTip(_(
            "从 txt / csv 导入生词，或从 json 备份恢复"))
        self._btn_import.clicked.connect(self._import_words)
        btns.addWidget(self._btn_import)
        self._btn_export = QPushButton(_("导出…"))
        self._btn_export.setToolTip(_(
            "先选要导出的生词本和导出格式（默认全部生词本 / CSV）"))
        self._btn_export.clicked.connect(self._export_words)
        btns.addWidget(self._btn_export)
        self._btn_close = QPushButton(_("关闭"))
        self._btn_close.clicked.connect(self.close)
        btns.addWidget(self._btn_close)
        layout.addLayout(btns)

    # ------------------------------------------------------------------ 刷新
    def refresh(self):
        stats = self._wordbook.stats()
        counts = stats["groups"]

        kind = self._current_kind()
        # 「全部」只统计当前 tab 的属性，否则生词本 tab 会把词汇库词算进去
        tab_all = len(self._wordbook.words(ALL_GROUPS, kind=kind))
        self._group_list.blockSignals(True)
        self._group_list.clear()
        self._add_group_item(
            _("全部（{}）").format(tab_all), ALL_GROUPS, _("全部"))
        for g in self._wordbook.groups():
            if g.kind != kind:              # 另一个 tab 的单词本不混进来
                continue
            self._add_group_item(
                f"{g.name}（{counts.get(g.id, 0)}）", g.id, g.name, g.kind,
                g.color)
        # 分组可能已经不存在（例如配置里还留着被删掉的分组 id）：
        # 这时必须回退到「全部」，否则会出现「左栏高亮『全部（N）』、
        # 右侧却按失效 id 查词而一片空白」，要手点一下分组才恢复。
        row = self._row_of_group(self._current_group)
        if row < 0:
            self._current_group = ALL_GROUPS
            row = self._row_of_group(ALL_GROUPS)
        self._group_list.setCurrentRow(max(row, 0))
        self._group_list.blockSignals(False)

        self._refresh_group_icons()
        self._refresh_words()

    def refresh_if_visible(self):
        if self.isVisible():
            self.refresh()

    def select_group(self, group_id: int):
        """切换到指定分组（主窗口打开本窗口时同步顶栏选中的分组）。

        窗口是复用的，每次打开都清掉上回留下的搜索词，免得下次打开时
        生词列表看起来「少了一半」却找不到原因。
        """
        self._search.blockSignals(True)
        self._search.clear()
        self._search.blockSignals(False)
        if group_id > 0:
            # 顶栏选中了词汇库时自动落到词汇库 tab；屏蔽信号以免重置分组。
            kind = self._wordbook.group_kind(group_id)
            if kind:
                self._set_mode(kind)
        self._current_group = group_id
        self._note = ""
        self.refresh()

    def _add_group_item(self, text: str, group_id: int, name: str = "",
                        kind: str = "", color: str = ""):
        item = QListWidgetItem(text)
        item.setData(Qt.ItemDataRole.UserRole, group_id)
        item.setData(_NAME_ROLE, name)
        if group_id == ALL_GROUPS:
            font = item.font()
            font.setBold(True)
            item.setFont(font)
            item.setForeground(Qt.GlobalColor.darkGray)
        else:
            item.setData(_KIND_ROLE, kind or GROUP_KIND_VOCAB)
            item.setData(_COLOR_ROLE, color)
        self._group_list.addItem(item)

    def _row_of_group(self, group_id: int) -> int:
        """返回该分组在左栏的行号；不存在时返回 -1（调用方负责回退）。"""
        for i in range(self._group_list.count()):
            if self._group_list.item(i).data(Qt.ItemDataRole.UserRole) == group_id:
                return i
        return -1

    def _refresh_words(self):
        keyword = self._search.text().strip()
        kind = self._current_kind()
        if self._current_group == ALL_GROUPS:
            # 当前 tab 的「全部」：只列这个属性下的词，跨 tab 的词不串台
            words = self._wordbook.words(ALL_GROUPS, keyword=keyword, kind=kind)
            total = len(self._wordbook.words(ALL_GROUPS, kind=kind))
        else:
            words = self._wordbook.words(self._current_group, keyword=keyword)
            total = self._wordbook.stats()["groups"].get(
                self._current_group, 0)
        self._word_list.clear()
        for word, added_at in words:
            item = QListWidgetItem(
                _("{}    （{}）").format(word, added_at))
            item.setData(Qt.ItemDataRole.UserRole, word)
            self._word_list.addItem(item)

        if keyword:
            text = _("「{}」匹配 {} 个（共 {} 个） · 双击查词").format(
                self._current_group_name(), len(words), total)
        elif kind == GROUP_KIND_LIBRARY:
            text = _("「{}」共 {} 个词汇 · 双击查词").format(
                self._current_group_name(), total)
        else:
            text = _("「{}」共 {} 个生词 · 双击查词").format(
                self._current_group_name(), total)
        if self._note:
            text += f" · {self._note}"
        self._count_text = text
        self._elide_count_label()

    def _elide_count_label(self):
        """计数行按当前可用宽度裁成「…」，长导入反馈不撑宽布局。"""
        text = getattr(self, "_count_text", "")
        label = self._count_label
        width = max(40, label.width())
        elided = QFontMetrics(label.font()).elidedText(
            text, Qt.TextElideMode.ElideRight, width)
        # 避免 elide 结果与旧文本相同却仍触发重绘
        if label.text() != elided:
            label.setText(elided)

    def _current_group_name(self) -> str:
        """当前分组的名称（不带计数后缀），跨语言安全。

        名称在 _add_group_item 里以 UserRole+1 单独存了一份，
        避免靠「（）」括号切分——英文译文用的是半角括号，切分会失效。
        """
        item = self._group_list.currentItem()
        if item is None:
            return ""
        return item.data(_NAME_ROLE) or ""

    def _toggle_group_kind(self):
        gid = self._current_group
        if gid <= 0:
            return
        to_library = not self._wordbook.is_library_group(gid)
        target = (GROUP_KIND_LIBRARY if to_library else GROUP_KIND_VOCAB)
        self._wordbook.set_group_kind(gid, target)
        name = self._current_group_name()
        self._note = (_("已把「{}」设为词汇库").format(name) if to_library
                      else _("已把「{}」设为生词本").format(name))
        # 切换后这个单词本会移到另一个 tab，跟着过去并保持它选中。
        self._set_mode(target)
        self.refresh()
        self.groupsChanged.emit()

    # ------------------------------------------------------------------ 分组
    def _on_group_changed(self, current, previous):  # noqa: ARG002
        if current is None:
            return
        gid = current.data(Qt.ItemDataRole.UserRole)
        if gid is None:
            return
        self._current_group = gid
        self._note = ""
        self._refresh_words()

    def _new_group(self):
        if self._current_kind() != GROUP_KIND_VOCAB:
            return                      # 词汇库 tab 的新建项是禁用的，兜底
        choice = NewGroupDialog.prompt(
            self, config=self._config, theme_manager=self._theme_manager,
            kind=GROUP_KIND_VOCAB, allow_kind_change=False)
        if choice is None:
            return
        name, _kind = choice
        if self._wordbook.add_group(name, GROUP_KIND_VOCAB) is None:
            QMessageBox.warning(
                self, _("新建生词本"), _("单词本「{}」已存在。").format(name))
            return
        self._note = _("已新建生词本「{}」").format(name)
        self.refresh()
        self.groupsChanged.emit()

    def _rename_group(self):
        gid = self._current_group
        if gid <= 0:
            return
        old = self._wordbook.group_name(gid)
        name, ok = QInputDialog.getText(
            self, _("重命名单词本"), _("单词本名称："), text=old)
        if not ok:
            return
        name = (name or "").strip()
        if not name or name == old:
            return
        if not self._wordbook.rename_group(gid, name):
            QMessageBox.warning(
                self, _("重命名单词本"), _("单词本「{}」已存在。").format(name))
            return
        self._note = _("已重命名为「{}」").format(name)
        self.refresh()
        self.groupsChanged.emit()

    def _delete_group(self):
        gid = self._current_group
        if gid <= 0:
            return
        if gid == DEFAULT_GROUP_ID:
            QMessageBox.information(
                self, _("删除单词本"),
                _("「默认生词本」不可删除（可重命名）。\n"
                  "它是点 ★ 时的兜底单词本，删除后新收藏的生词将无处可放。"))
            return
        name = self._wordbook.group_name(gid)
        btn = QMessageBox.question(
            self, _("删除单词本"),
            _("确定删除单词本「{}」？\n"
              "只属于本单词本的词会被直接删除，不可恢复；"
              "同时属于其它单词本的词会保留其它归属。").format(name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if btn != QMessageBox.StandardButton.Yes:
            return
        n = self._wordbook.remove_group(gid, with_words=True)
        self._note = _("已删除单词本「{}」及其中的 {} 个单词").format(name, n)
        self._current_group = ALL_GROUPS
        self.refresh()
        self.groupsChanged.emit()
        self.wordsChanged.emit()

    def _move_group(self, delta: int):
        gid = self._current_group
        if gid <= 0:
            return
        groups = self._wordbook.groups()
        kind = self._current_kind()
        # 只在本 tab 可见的单词本之间换位置，另一个 tab 的顺序保持原样。
        visible = [g.id for g in groups if g.kind == kind]
        if gid not in visible:
            return
        pos = visible.index(gid)
        target = pos + delta
        if not (0 <= target < len(visible)):
            return
        visible[pos], visible[target] = visible[target], visible[pos]
        it = iter(visible)
        ids = [next(it) if g.kind == kind else g.id for g in groups]
        self._wordbook.reorder_groups(ids)
        self.refresh()
        self.groupsChanged.emit()

    def _build_group_menu(self, on_item: bool):
        """构造分组栏右键菜单，返回 (menu, actions)。

        on_item=False 表示右键点在列表空白处：此时只允许「新建」，其余项
        全部禁用——原来左下角那排按钮没有「对谁操作」的上下文，收进菜单后
        必须以「被右键的那一项」为目标，不能悄悄作用到旧选中项上。
        """
        menu = QMenu(self)
        actions = {}
        if self._current_kind() == GROUP_KIND_VOCAB:
            actions["new"] = menu.addAction(_("新建生词本…"))
        else:
            # 词汇库只能通过导入备份、或把生词本切换属性得到；这里给出
            # 置灰项 + 说明，比悄悄什么都不显示更容易让用户找到正确入口。
            actions["new"] = menu.addAction(_("新建词汇库…"))
            actions["new"].setEnabled(False)
            actions["new"].setToolTip(_(
                "词汇库不能右键新建：请导入备份，或把生词本切换为词汇库。"))
        menu.addSeparator()
        actions["rename"] = menu.addAction(_("重命名…"))
        actions["delete"] = menu.addAction(_("删除单词本…"))
        menu.addSeparator()
        gid = self._current_group
        to_library = not (self._wordbook.is_library_group(gid) if gid > 0
                          else False)
        # 菜单项显示「切换过去」的目标属性。默认生词本也允许切换——
        # 用户可能想把兜底分组整体设为受保护的词汇库。
        actions["kind"] = menu.addAction(
            _("设为词汇库") if to_library else _("设为生词本"))
        actions["kind"].setToolTip(_(
            "词汇库已锁定：不能加入或移出单词；"
            "生词本可自由增删。切换只改单词本属性，不改动其中的单词。"))
        menu.addSeparator()
        actions["up"] = menu.addAction(_("上移"))
        actions["down"] = menu.addAction(_("下移"))

        real = on_item and gid > 0
        actions["rename"].setEnabled(real)
        # 默认生词本不可删除（保证 ★ 始终有可加入的分组），但可重命名
        actions["delete"].setEnabled(real and gid != DEFAULT_GROUP_ID)
        actions["kind"].setEnabled(real)
        actions["up"].setEnabled(real)
        actions["down"].setEnabled(real)
        return menu, actions

    def _group_menu(self, pos):
        item = self._group_list.itemAt(pos)
        # 右键直接作用于被点的分组，而不是之前选中的那一项
        if item is not None and item is not self._group_list.currentItem():
            self._group_list.setCurrentItem(item)
        menu, actions = self._build_group_menu(item is not None)
        chosen = menu.exec(self._group_list.viewport().mapToGlobal(pos))
        if chosen is None:      # 用户按 Esc / 点了别处取消
            return
        if chosen is actions["new"]:
            self._new_group()
        elif chosen is actions["rename"]:
            self._rename_group()
        elif chosen is actions["delete"]:
            self._delete_group()
        elif chosen is actions["kind"]:
            self._toggle_group_kind()
        elif chosen is actions["up"]:
            self._move_group(-1)
        elif chosen is actions["down"]:
            self._move_group(1)

    # ------------------------------------------------------------------ 生词
    def _selected_words(self) -> list[str]:
        words = []
        for item in self._word_list.selectedItems():
            w = item.data(Qt.ItemDataRole.UserRole)
            if w:
                words.append(w)
        return words

    def _on_double_clicked(self, item: QListWidgetItem):
        word = item.data(Qt.ItemDataRole.UserRole)
        if word:
            self.lookupRequested.emit(word)

    def _lookup_first(self):
        """搜索框里按回车：直接查第一条匹配结果（与查询历史窗口一致）。"""
        item = self._word_list.item(0)
        if item is not None:
            self._on_double_clicked(item)

    def _build_add_to_group_menu(self):
        """构造「加入到生词本」子菜单，返回 (menu, actions)。

        actions 把每个 QAction 映射到 (group_id, group_name)；「新建生词本…」
        映射为 None。这样右键菜单可以做真实的子菜单（层级在词表菜单内），
        不再从底部按钮弹一个位置突兀的独立菜单。
        """
        menu = QMenu(_("加入到生词本"), self)
        actions = {}
        # 只列生词本属性的单词本：词汇库是锁定的归档，不在这个菜单里出现。
        for g in self._wordbook.groups():
            if g.kind == GROUP_KIND_LIBRARY:
                continue
            actions[menu.addAction(g.name)] = (g.id, g.name)
        menu.addSeparator()
        # 注意不要把 _() 直接写进下标赋值目标：i18n 扫描器会把它误判成
        # 给 `_` 赋值（真实的 UnboundLocalError 陷阱就长这样）。
        act_new = menu.addAction(_("新建生词本…"))
        actions[act_new] = None
        return menu, actions

    def _handle_add_choice(self, words, chosen, actions):
        """执行「加入到生词本」菜单选择；words 是右键时锁定的选中词。"""
        if chosen is None or chosen not in actions:
            return
        target = actions[chosen]
        if target is None:
            choice = NewGroupDialog.prompt(
                self, config=self._config, theme_manager=self._theme_manager,
                kind=GROUP_KIND_VOCAB, allow_kind_change=False)
            if choice is None:
                return
            name, _kind = choice
            g = self._wordbook.add_group(name, GROUP_KIND_VOCAB)
            if g is None:
                QMessageBox.warning(
                    self, _("新建生词本"),
                    _("单词本「{}」已存在。").format(name))
                return
            gid, gname = g.id, g.name
            self.groupsChanged.emit()
        else:
            gid, gname = target
            if self._wordbook.is_library_group(gid):
                QMessageBox.information(
                    self, _("加入到生词本"),
                    _("「{}」是词汇库，已锁定，不能加入新词。").format(gname))
                return

        added = self._wordbook.add_words(words, gid)
        self._note = _("已把 {} 个生词加入「{}」（{} 个已在其中）").format(
            added, gname, len(words) - added)
        self.refresh()
        self.groupsChanged.emit()
        self.wordsChanged.emit()

    def _add_to_group(self, words=None):
        """独立弹菜单的兼容入口（词表右键走子菜单，不用这个方法）。"""
        words = words if words is not None else self._selected_words()
        if not words:
            QMessageBox.information(
                self, _("加入到生词本"),
                _("请先在右侧选择生词（可按住 Ctrl / Shift 多选）。"))
            return
        menu, actions = self._build_add_to_group_menu()
        chosen = menu.exec(self._word_list.viewport().mapToGlobal(
            self._word_list.viewport().rect().center()))
        self._handle_add_choice(words, chosen, actions)

    def _remove_from_group(self, words=None):
        words = words if words is not None else self._selected_words()
        gid = self._current_group
        if not words or gid <= 0:
            return
        if self._wordbook.is_library_group(gid):
            # 词汇库完全锁定：连确认框都不弹，菜单项也已置灰
            return
        name = self._current_group_name()
        # 「移除」从词表右键触发，容易在点右键时误选到相邻项；加二次确认。
        btn = QMessageBox.question(
            self, _("从单词本移除"),
            _("确定从「{}」移除选中的 {} 个生词？\n"
              "只解除本分组归属，单词本体不会删除；若只属于本分组，"
              "会自动归入「默认生词本」。").format(name, len(words)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if btn != QMessageBox.StandardButton.Yes:
            return
        removed = self._wordbook.remove_words_from_group(words, gid)
        self._note = _("已从「{}」移除 {} 个生词").format(name, removed)
        self.refresh()
        self.groupsChanged.emit()
        self.wordsChanged.emit()

    # ------------------------------------------------------------ 导入 / 导出
    @staticmethod
    def _write_text(path: str, text: str, encoding: str):
        with open(path, "w", encoding=encoding, newline="") as f:
            f.write(text)

    @staticmethod
    def _safe_name(name: str) -> str:
        """去掉文件名里不能用的字符（分组名是用户随便起的）。"""
        for ch in '\\/:*?"<>|':
            name = name.replace(ch, "_")
        return name.strip() or "生词本"

    def _ask_export_options(self):
        """导出第一步：选生词本范围 + 格式。取消返回 None。

        单独拆成方法，界面测试可以直接替换它，不必进对话框的事件循环。
        """
        stats = self._wordbook.stats()
        items = [(g.id, g.name, stats["groups"].get(g.id, 0))
                 for g in self._wordbook.groups()]
        dlg = ExportOptionsDialog(
            items, config=self._config,
            theme_manager=self._theme_manager, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.selected_group_ids, dlg.format

    def _export_words(self):
        choice = self._ask_export_options()
        if choice is None:
            return
        group_ids, ext = choice

        # group_ids=None 时就是原来的「全部」，数据逐字节不变；选了具体分组
        # 时，行里的 groups/group_added_at 也已收敛到那些分组，所以三种格式
        # 都直接用这份 rows，不再像旧版 JSON 那样另取全库。
        rows = self._wordbook.export_rows(ALL_GROUPS, group_ids=group_ids)
        if not rows:
            QMessageBox.information(
                self, _("导出"), _("所选生词本里没有可导出的生词。"))
            return

        wanted = None if group_ids is None else set(group_ids)
        groups = [g for g in self._wordbook.groups()
                  if wanted is None or g.id in wanted]
        if wanted is None:
            scope = _("全部")
        elif len(groups) == 1:
            scope = groups[0].name
        else:
            scope = _("{} 等 {} 个单词本").format(
                groups[0].name if groups else "", len(groups))
        stamp = datetime.now().strftime("%Y%m%d")
        default = f"TinyDict-{self._safe_name(scope)}-{stamp}.{ext}"

        path, _chosen = QFileDialog.getSaveFileName(
            self, _("导出生词本"), default, _export_filter(ext))
        if not path:
            return
        # 格式已在上一步选定，手输的其它后缀统一纠正，避免「文件名 .json
        # 里装的却是 CSV 内容」这种错位。
        if _io.ext_of(path) != ext:
            path = f"{os.path.splitext(path)[0]}.{ext}"

        try:
            if ext == "txt":
                self._write_text(path, _io.dump_txt(rows), "utf-8")
            elif ext == "csv":
                # utf-8-sig：带 BOM，Excel 双击打开不乱码
                self._write_text(path, _io.dump_csv(rows), "utf-8-sig")
            else:
                # 顶层 groups 只写所选分组，所以连没有生词的空分组也能保留
                self._write_text(
                    path,
                    _io.dump_json(
                        rows, [g.name for g in groups],
                        datetime.now().isoformat(timespec="seconds"),
                        group_kinds={g.name: g.kind for g in groups},
                        group_colors={g.name: g.color for g in groups}),
                    "utf-8")
        except OSError as e:
            QMessageBox.warning(
                self, _("导出失败"), _("写入文件失败：\n{}").format(e))
            return

        self._note = _("已导出 {} 个生词到 {}").format(
            len(rows), os.path.basename(path))
        self._refresh_words()

    def _import_words(self):
        path, _chosen = QFileDialog.getOpenFileName(
            self, _("导入生词"), "", _IMPORT_FILTER)
        if not path:
            return
        try:
            # utf-8-sig：兼容 Excel 导出的带 BOM 的 CSV
            with open(path, "r", encoding="utf-8-sig", errors="replace") as f:
                text = f.read()
        except OSError as e:
            QMessageBox.warning(
                self, _("导入失败"), _("读取文件失败：\n{}").format(e))
            return

        # 只认扩展名不够：用户把 JSON 另存为 .txt、或转发时丢了后缀，
        # 它会被当词表逐行导入成一堆垃圾词（与 Android 的分流规则一致）。
        if _io.is_backup(text, path):
            self._import_backup(text)
            return

        rows = _io.parse_rows(text)
        if not rows:
            QMessageBox.information(
                self, _("导入"),
                _("没有从「{}」读到生词。\n"
                  "纯文本每行写一个词；带表头的 CSV 会按原分组还原。").format(
                    os.path.basename(path)))
            return
        if any(row["groups"] for row in rows):
            # 文件里写了分组：按原名还原，不再让用户挑一个分组把归属抹平
            self._import_rows(rows)
        else:
            self._import_plain([row["word"] for row in rows],
                               os.path.basename(path),
                               [row["added_at"] for row in rows])

    def _import_rows(self, rows: list):
        """带归属的 CSV：按文件里的分组名还原，并保留各分组各自的收藏时间。"""
        names: list = []
        for row in rows:
            for name in row["groups"]:
                if name not in names:
                    names.append(name)
        attributed = sum(1 for row in rows if row["groups"])
        plain = len(rows) - attributed
        default_name = (self._wordbook.group_name(DEFAULT_GROUP_ID)
                        or "默认生词本")
        shown = "、".join(names[:5])
        if len(names) > 5:
            shown = _("{} 等 {} 个").format(shown, len(names))
        extra = (_("\n另有 {} 个词没写单词本，将放入「{}」。").format(
            plain, default_name) if plain else "")
        btn = QMessageBox.question(
            self, _("导入 {} 个生词").format(len(rows)),
            _("文件里记录了 {} 个生词的单词本：{}。\n"
              "这些词会回到原来的单词本，并保留各自的收藏时间；"
              "本机没有的同名单词本会自动新建。{}\n"
              "与现有数据合并，不会删除任何已有的单词本或生词。").format(
                attributed, shown, extra),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if btn != QMessageBox.StandardButton.Yes:
            return
        stat = self._wordbook.restore_rows(rows)
        self._note = _("已导入备份：新增 {} 个生词、"
                       "{} 条单词本归属、{} 个单词本").format(
                           stat['words'], stat['tags'], stat['groups'])
        self.refresh()
        self.groupsChanged.emit()
        self.wordsChanged.emit()

    def _import_plain(self, words: list, filename: str,
                      added_times: list = None):
        """弹窗选择导入到哪个单词本（含词汇库），或新建一个。

        弹窗替代原先挂在导入按钮下方的临时菜单：目标更醒目，新建时名称
        预填「文件名去扩展名」且可改、属性可选生词本 / 词汇库。导入是写入
        词汇库的正当入口，故写词走 allow_library=True（恢复语义）。
        文件里写了词级收藏时间时一并还原，而不是记成「导入那一刻」。
        """
        choice = ImportTargetDialog.prompt(
            self, groups=self._wordbook.groups(),
            default_name=name_without_extension(filename),
            count=len(words), config=self._config,
            theme_manager=self._theme_manager)
        if choice is None:
            return
        gid, name, kind = choice

        if gid == 0:                       # 新建单词本
            g = self._wordbook.add_group(name, kind)
            if g is None:
                QMessageBox.warning(
                    self, _("导入到单词本"),
                    _("单词本「{}」已存在。").format(name))
                return
            gid, gname = g.id, g.name
            self.groupsChanged.emit()
        else:
            gname = next((x.name for x in self._wordbook.groups()
                          if x.id == gid), "")

        if added_times and any((t or "").strip() for t in added_times):
            added = self._wordbook.add_words_with_times(
                list(zip(words, added_times)), gid, allow_library=True)
        else:
            added = self._wordbook.add_words(
                words, gid, allow_library=True)
        dup = len(words) - added
        self._note = (_("已从 {} 导入 {} 个生词到「{}」{}").format(
            filename, added, gname,
            _("（{} 个已在其中）").format(dup) if dup else ""))
        self.refresh()
        self.groupsChanged.emit()
        self.wordsChanged.emit()

    def _import_backup(self, text: str):
        try:
            payload = _io.parse_backup(text)
        except ValueError as e:
            QMessageBox.warning(self, _("导入失败"), str(e))
            return
        words = payload["words"]
        if not words:
            QMessageBox.information(self, _("导入"), _("备份文件里没有生词。"))
            return
        btn = QMessageBox.question(
            self, _("导入备份"),
            _("备份包含 {} 个生词、{} 个单词本。\n"
              "记录了每个词的归属与各单词本各自的收藏时间，将按原名还原；\n"
              "与现有数据合并，不会删除任何已有的单词本或生词。").format(
                len(words), len(payload['groups'])),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes)
        if btn != QMessageBox.StandardButton.Yes:
            return

        stat = self._wordbook.restore(payload)
        self._note = (_("已导入备份：新增 {} 个生词、"
                        "{} 条单词本归属、{} 个单词本").format(
                            stat['words'], stat['tags'], stat['groups']))
        self.refresh()
        self.groupsChanged.emit()
        self.wordsChanged.emit()

    def _build_word_menu(self, words):
        """构造词表右键菜单；「加入到生词本」是其中的真实子菜单。

        返回 (menu, add_actions, act_lookup, act_remove)，拆成独立方法既便于
        测试，也避免菜单层级和动作散落在事件处理里。不再提供「彻底删除」：
        想去掉词用「从本单词本移除」，只解除归属、不删词本体。
        """
        menu = QMenu(self)
        act_lookup = menu.addAction(_("查词"))
        menu.addSeparator()
        add_menu, add_actions = self._build_add_to_group_menu()
        menu.addMenu(add_menu)
        act_remove = menu.addAction(
            _("从「{}」移除").format(self._current_group_name())
            if self._current_group > 0 else _("从本单词本移除"))
        is_library = (self._current_group > 0
                      and self._wordbook.is_library_group(self._current_group))
        act_remove.setEnabled(self._current_group > 0 and bool(words)
                              and not is_library)
        if is_library:
            act_remove.setToolTip(_("词汇库已锁定，不能移出其中的单词"))
        return menu, add_actions, act_lookup, act_remove

    def _word_menu(self, pos):
        item = self._word_list.itemAt(pos)
        if item is None:
            return
        # 右键项不在当前多选集合里时先选中它：菜单应作用于被右键的词，
        # 不是旧的选择（和分组栏右键的处理保持一致）。
        if item not in self._word_list.selectedItems():
            self._word_list.setCurrentItem(item)
        words = self._selected_words()

        menu, add_actions, act_lookup, act_remove = self._build_word_menu(words)
        chosen = menu.exec(self._word_list.viewport().mapToGlobal(pos))
        if chosen is None:
            return
        if chosen is act_lookup:
            self._on_double_clicked(item)
        elif chosen in add_actions:
            self._handle_add_choice(words, chosen, add_actions)
        elif chosen is act_remove:
            self._remove_from_group(words)
