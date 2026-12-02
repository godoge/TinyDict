"""分组属性（生词本 / 词汇库）回归测试。

覆盖：
- 数据层：分组 kind 读写、迁移、切换；词汇库锁定（不可加入、不可移出、
  不可彻底删除 / 清空）。
- UI 层：底部与右键都没有「彻底删除 / 清空」，词汇库分组的加入与移除
  都禁用；分组图标区分属性、右键菜单接管全部操作（含作用于被右键项）。

运行：``QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe _group_kind_test.py``
"""

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QMessageBox, QSizePolicy, QSplitter,
)

from tinydict.core.database import (
    ALL_GROUPS, BOOK_COLORS, Database, GROUP_KIND_LIBRARY, GROUP_KIND_VOCAB,
)
from tinydict.core.wordbook import WordBook
from tinydict.ui.wordbook_dialog import WordbookDialog, _COLOR_ROLE


class _DbCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "g.db")
        self.addCleanup(self._close)
        self.wb = WordBook(self.db)

    def _close(self):
        try:
            self.db.conn().close()
        except Exception:
            pass

    def _lib(self, name="词汇库"):
        return self.wb.add_group(name, GROUP_KIND_LIBRARY)

    def _vocab(self, name="生词本"):
        return self.wb.add_group(name, GROUP_KIND_VOCAB)

    def _locked_lib(self, word, name="词汇库"):
        """造一个「已锁定的词汇库 + 其中一个词」。

        词汇库不再接受新词，所以必须走真实工作流：先在普通分组加词，
        再把该分组切换为词汇库（而不是直接 add 到一个已锁定的库）。
        """
        g = self._vocab(name)
        self.wb.add(word, g.id)
        self.wb.set_group_kind(g.id, GROUP_KIND_LIBRARY)
        return g


class DataLayerTests(_DbCase):
    def test_新库分组默认生词本属性(self):
        g = self._vocab("普通")
        self.assertEqual(g.kind, GROUP_KIND_VOCAB)
        self.assertEqual(self.wb.group_kind(g.id), GROUP_KIND_VOCAB)
        self.assertFalse(self.wb.is_library_group(g.id))

    def test_词汇库分组属性正确(self):
        g = self._lib()
        self.assertEqual(g.kind, GROUP_KIND_LIBRARY)
        self.assertTrue(self.wb.is_library_group(g.id))

    def test_切换属性(self):
        g = self._vocab()
        self.assertTrue(self.wb.set_group_kind(g.id, GROUP_KIND_LIBRARY))
        self.assertTrue(self.wb.is_library_group(g.id))
        self.assertTrue(self.wb.set_group_kind(g.id, GROUP_KIND_VOCAB))
        self.assertFalse(self.wb.is_library_group(g.id))

    def test_非法属性被拒绝(self):
        g = self._vocab()
        self.assertFalse(self.wb.set_group_kind(g.id, "bogus"))
        self.assertEqual(self.wb.group_kind(g.id), GROUP_KIND_VOCAB)

    def test_新建单词本自动取色且尽量不撞色(self):
        colors = [self._vocab(f"本{i}").color for i in range(6)]
        self.assertEqual(len(set(colors)), 6)
        self.assertTrue(all(c in BOOK_COLORS for c in colors))
        # 色板用尽后从用得最少的颜色开始复用
        self.assertEqual(self._vocab("本7").color, colors[0])

    def test_指定颜色只接受色板内的值(self):
        g = self.wb.add_group("指定色", GROUP_KIND_LIBRARY, "#FF9500")
        self.assertEqual(g.color, "#FF9500")
        bad = self.wb.add_group("乱色", GROUP_KIND_VOCAB, "#123456")
        self.assertIn(bad.color, BOOK_COLORS)

    def test_按词查词汇库只返回词汇库且带颜色(self):
        lib = self._vocab("归档")
        self.wb.add("Apple", lib.id)
        self.wb.set_group_kind(lib.id, GROUP_KIND_LIBRARY)
        voc = self._vocab("生词")
        self.wb.add("Apple", voc.id)

        libs = self.wb.groups_of_word("Apple", GROUP_KIND_LIBRARY)
        self.assertEqual([g.name for g in libs], ["归档"])
        self.assertEqual(libs[0].color, lib.color)
        self.assertEqual(len(self.wb.groups_of_word("Apple")), 2)
        self.assertEqual(self.wb.groups_of_word("不存在"), [])

    def test_旧库升级保留原行为(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: self._rmtree(d))
        p = Path(d) / "old.db"
        c = sqlite3.connect(p)
        c.executescript(
            "CREATE TABLE wordbook_groups(id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " name TEXT NOT NULL UNIQUE, sort_order INTEGER DEFAULT 0,"
            " created_at TEXT);"
            "CREATE TABLE wordbook(word TEXT PRIMARY KEY, added_at TEXT);"
            "CREATE TABLE wordbook_tags(word TEXT NOT NULL, group_id INTEGER NOT NULL,"
            " added_at TEXT, PRIMARY KEY(word,group_id));"
            "INSERT INTO wordbook_groups VALUES(1,'默认分组',0,'');"
            "INSERT INTO wordbook_groups VALUES(2,'旧分组',1,'');"
            "INSERT INTO wordbook VALUES('Apple','');"
            "INSERT INTO wordbook_tags VALUES('Apple',2,'');"
            "PRAGMA user_version=2;")
        c.commit()
        c.close()
        db = Database(p)
        wb = WordBook(db)
        self.addCleanup(lambda: db.conn().close())
        self.assertEqual(db.conn().execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertTrue(all(g.kind == GROUP_KIND_VOCAB for g in wb.groups()))
        self.assertTrue(wb.has("Apple"))
        self.assertEqual(wb.groups_of("Apple"), ["旧分组"])
        # v4 迁移：旧库里的「默认分组」改名，不动用户自建的分组
        self.assertEqual([g.name for g in wb.groups()],
                         ["默认生词本", "旧分组"])
        # v5 迁移：旧库每本都补上颜色，且两本不撞色
        colors = [g.color for g in wb.groups()]
        self.assertTrue(all(c in BOOK_COLORS for c in colors))
        self.assertEqual(len(set(colors)), 2)

    def test_已重命名的默认本迁移时不被覆盖(self):
        d = tempfile.mkdtemp()
        self.addCleanup(lambda: self._rmtree(d))
        p = Path(d) / "renamed.db"
        c = sqlite3.connect(p)
        c.executescript(
            "CREATE TABLE wordbook_groups(id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " name TEXT NOT NULL UNIQUE, sort_order INTEGER DEFAULT 0,"
            " created_at TEXT, kind TEXT NOT NULL DEFAULT 'vocab');"
            "CREATE TABLE wordbook(word TEXT PRIMARY KEY, added_at TEXT);"
            "CREATE TABLE wordbook_tags(word TEXT NOT NULL, group_id INTEGER NOT NULL,"
            " added_at TEXT, PRIMARY KEY(word,group_id));"
            "INSERT INTO wordbook_groups VALUES(1,'我的收藏',0,'','vocab');"
            "PRAGMA user_version=3;")
        c.commit()
        c.close()
        db = Database(p)
        self.addCleanup(lambda: db.conn().close())
        self.assertEqual([g.name for g in WordBook(db).groups()], ["我的收藏"])

    def test_旧备份的默认分组不产生第二个默认本(self):
        self.wb.restore({
            "groups": ["默认分组", "自定义"],
            "words": [{"word": "Apple", "groups": ["默认分组"],
                       "added_at": "2026-01-01T00:00:00"}],
        })
        names = [g.name for g in self.wb.groups()]
        self.assertNotIn("默认分组", names)
        self.assertIn("默认生词本", names)
        self.assertEqual(self.wb.groups_of("Apple"), ["默认生词本"])

    def test_备份还原保留词汇库属性与词(self):
        from tinydict.core import wordbook_io as io
        lib = self._locked_lib("Apple", "归档")
        rows = self.wb.export_rows(ALL_GROUPS, group_ids=[lib.id])
        text = io.dump_json(
            rows, [lib.name], group_kinds={lib.name: GROUP_KIND_LIBRARY})

        d = tempfile.mkdtemp()
        self.addCleanup(lambda: self._rmtree(d))
        db2 = Database(Path(d) / "restore.db")
        self.addCleanup(lambda: db2.conn().close())
        wb2 = WordBook(db2)
        wb2.restore(io.parse_backup(text))
        restored = next(g for g in wb2.groups() if g.name == "归档")
        self.assertEqual(restored.kind, GROUP_KIND_LIBRARY)
        self.assertTrue(wb2.has("Apple"))
        self.assertEqual([w for w, _ in wb2.words(restored.id)], ["Apple"])
        # 还原出来的词汇库同样锁定，不能继续往里加词
        self.assertEqual(wb2.add("Banana", restored.id), 0)

    def test_旧备份没有属性字段时按生词本还原(self):
        from tinydict.core import wordbook_io as io
        text = io.dump_json([("Apple", "2026-01-01T00:00:00", ["普通"], [])],
                            ["普通"])
        payload = io.parse_backup(text)
        self.assertEqual(payload["group_kinds"], {})
        self.wb.restore(payload)
        g = next(g for g in self.wb.groups() if g.name == "普通")
        self.assertEqual(g.kind, GROUP_KIND_VOCAB)

    def test_词汇库词不可彻底删除(self):
        self._locked_lib("Apple")
        self.assertTrue(self.wb.is_word_in_library("Apple"))
        self.assertFalse(self.wb.remove("Apple"))
        self.assertTrue(self.wb.has("Apple"))

    def test_跨组归属时在词汇库就受保护(self):
        lib = self._locked_lib("Apple")
        voc = self._vocab()
        self.wb.add("Apple", voc.id)
        self.assertFalse(self.wb.remove("Apple"))
        self.assertTrue(self.wb.has("Apple"))
        self.assertEqual(set(self.wb.groups_of("Apple")), {"词汇库", "生词本"})

    def test_纯生词本词可正常删除(self):
        voc = self._vocab()
        self.wb.add("Apple", voc.id)
        self.assertTrue(self.wb.remove("Apple"))
        self.assertFalse(self.wb.has("Apple"))

    def test_删除单词本直接删词不塞回默认本(self):
        voc = self._vocab()
        self.wb.add("Only", voc.id)
        self.wb.remove_group(voc.id, with_words=True)
        self.assertFalse(self.wb.has("Only"))
        self.assertEqual(self.wb.groups_of("Only"), [])

    def test_删除单词本时跨组归属的词保留其它归属(self):
        voc, other = self._vocab("待删除"), self._vocab("保留")
        self.wb.add("Shared", voc.id)
        self.wb.add("Shared", other.id)
        self.wb.remove_group(voc.id, with_words=True)
        self.assertTrue(self.wb.has("Shared"))
        self.assertEqual(self.wb.groups_of("Shared"), ["保留"])

    def test_删除单词本时词汇库的词受保护(self):
        lib = self._locked_lib("Apple")
        self.wb.remove_group(lib.id, with_words=True)
        self.assertTrue(self.wb.has("Apple"))
        self.assertEqual(self.wb.groups_of("Apple"), ["默认生词本"])

    def test_不能往词汇库加词(self):
        lib = self._lib()
        self.assertEqual(self.wb.add("Apple", lib.id), 0)
        self.assertEqual(self.wb.add_words(["Apple", "Banana"], lib.id), 0)
        self.assertEqual(self.wb.add_words_with_times(
            [("Apple", "")], lib.id), 0)
        self.assertFalse(self.wb.has("Apple"))
        self.assertEqual(self.wb.words(lib.id), [])

    def test_不能从词汇库移出词(self):
        lib = self._locked_lib("Apple")
        # 无论生词本语义还是 ★ 取消收藏语义，词汇库的归属都不动
        self.assertFalse(self.wb.remove_from_group("Apple", lib.id))
        self.assertFalse(self.wb.remove_from_group(
            "Apple", lib.id, rehome=False))
        self.assertEqual(self.wb.remove_words_from_group(["Apple"], lib.id), 0)
        self.assertEqual(self.wb.groups_of("Apple"), ["词汇库"])
        self.assertTrue(self.wb.has("Apple"))

    def test_清空全部时词汇库词保留(self):
        self._locked_lib("keep")
        voc = self._vocab()
        self.wb.add("drop", voc.id)
        self.wb.clear()
        self.assertTrue(self.wb.has("keep"))
        self.assertFalse(self.wb.has("drop"))
        self.assertEqual(self.wb.groups_of("keep"), ["词汇库"])

    @staticmethod
    def _rmtree(d):
        try:
            import shutil
            shutil.rmtree(d, ignore_errors=True)
        except Exception:
            pass


class _DialogCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "ui.db")
        self.addCleanup(lambda: self.db.conn().close())
        self.wb = WordBook(self.db)
        # 词汇库锁定后不能再加词：先按生词本建组加词，再切换属性锁定
        self.lib = self.wb.add_group("词汇库")
        self.voc = self.wb.add_group("生词本")
        self.wb.add("Apple", self.lib.id)
        self.wb.set_group_kind(self.lib.id, GROUP_KIND_LIBRARY)
        self.wb.add("Banana", self.voc.id)
        self.dlg = WordbookDialog(self.wb)
        self.addCleanup(self.dlg.close)

    def _select(self, gid):
        # 词汇库只在词汇库 tab 列出，先切到对应 tab 再找行
        kind = self.wb.group_kind(gid) if gid > 0 else ""
        if kind and self.dlg._set_mode(kind):
            self.dlg.refresh()      # _set_mode 屏蔽信号，测试里手动重填列表
        for i in range(self.dlg._group_list.count()):
            it = self.dlg._group_list.item(i)
            if it.data(Qt.ItemDataRole.UserRole) == gid:
                self.dlg._group_list.setCurrentRow(i)
                self.app.processEvents()
                return
        self.fail(f"找不到分组 {gid}")

    def _shown_groups(self):
        return [self.dlg._group_list.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self.dlg._group_list.count())]

    def _shown_words(self):
        return [self.dlg._word_list.item(i).data(Qt.ItemDataRole.UserRole)
                for i in range(self.dlg._word_list.count())]

    def test_tab栏不滚动且左栏不会被压到出滚动箭头(self):
        """导入后 splitter 重分配也不能把生词本/词汇库 tab 挤没。

        回归：导入词表后左栏被压到 123px（两个 tab 需 196px），QTabBar
        默认画出左右滚动箭头、「词汇库」被遮住。现在关掉滚动按钮并给
        tab 栏 / 左栏 / 窗口各自硬下限，强压 splitter 也保持完整。
        """
        tabs = self.dlg._mode_tabs
        splitter = self.dlg.findChild(QSplitter)
        left = splitter.widget(0)

        self.assertFalse(tabs.usesScrollButtons())
        self.assertGreaterEqual(tabs.minimumWidth(), tabs.sizeHint().width())
        self.assertGreaterEqual(left.minimumWidth(), tabs.minimumWidth())
        self.assertFalse(splitter.isCollapsible(0))
        self.assertGreaterEqual(self.dlg.minimumWidth(), 700)

        # 模拟导入后 splitter 被重新分配：反复强压左栏，tab 仍完整可见
        for target in (0, 40, 100):
            splitter.setSizes([target, 900])
            self.app.processEvents()
            self.assertGreaterEqual(left.width(), tabs.minimumWidth())
            self.assertGreaterEqual(
                tabs.tabRect(tabs.count() - 1).right(), 0)
            self.assertLessEqual(
                tabs.tabRect(tabs.count() - 1).right(), tabs.width())

        # 窗口缩到最小也保持同样下限
        self.dlg.resize(300, 400)
        self.app.processEvents()
        self.assertGreaterEqual(self.dlg.width(), 700)
        self.assertGreaterEqual(tabs.width(), tabs.sizeHint().width())

    def test_超长导入提示不撑宽右栏不压缩左栏(self):
        """回归：导入反馈让计数行 sizeHint 到 669px，splitter 反压左栏。"""
        splitter = self.dlg.findChild(QSplitter)
        label = self.dlg._count_label

        self.dlg._note = (
            "已从 TinyDict-全部-20261202.txt 导入 0 个生词到「默认生词本」"
            "（121 个已在其中）")
        self.dlg.refresh()
        self.app.processEvents()

        # 计数行文字被 elide 成省略号（sizePolicy=Ignored 让它不参与
        # 右栏 minimumSizeHint，label 自身仍报告内容宽度是正常的）
        self.assertIn("…", label.text())
        self.assertLess(len(label.text()), len(self.dlg._count_text))
        self.assertEqual(label.sizePolicy().horizontalPolicy(),
                         QSizePolicy.Policy.Ignored)
        # 右栏最小宽度不再被长文本撑大，左栏 tab 完整
        self.assertLess(splitter.widget(1).minimumSizeHint().width(), 100)
        self.assertGreaterEqual(splitter.widget(0).width(),
                                self.dlg._mode_tabs.minimumWidth())
        self.assertLessEqual(
            self.dlg._mode_tabs.tabRect(self.dlg._mode_tabs.count() - 1).right(),
            self.dlg._mode_tabs.width())

    def test_鼠标拖拽分隔条不能把左栏压到下限以下(self):
        """回归：真实鼠标拖拽（不是 setSizes）曾绕开 minimumWidth。"""
        self.dlg.resize(758, 540)
        self.dlg.show()
        self.app.processEvents()
        splitter = self.dlg.findChild(QSplitter)
        tabs = self.dlg._mode_tabs

        def settle(n=6):
            for _ in range(n):
                self.app.processEvents()

        for gx in (10, 68, 100, 150):
            splitter.setSizes([220, 520])
            settle()
            handle = splitter.handle(1)
            center = handle.rect().center()
            gx0 = handle.mapToGlobal(center).x()
            QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=center)
            local = QPoint(gx - gx0, center.y())
            QTest.mouseMove(handle, local)
            settle()
            QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=local)
            settle()

            self.assertGreaterEqual(splitter.widget(0).width(),
                                    tabs.minimumWidth())
            self.assertGreaterEqual(tabs.width(), tabs.sizeHint().width())
            self.assertLessEqual(tabs.tabRect(tabs.count() - 1).right(),
                                 tabs.width())

    def test_词汇库不出现在加入菜单且移除禁用(self):
        self._select(self.lib.id)
        _, add_actions, _, act_remove = self.dlg._build_word_menu(["Apple"])
        self.assertFalse(act_remove.isEnabled())
        self.assertIn("锁定", act_remove.toolTip())
        # 词汇库是锁定的归档，加入菜单里根本不显示它
        self.assertNotIn(self.lib.id,
                         [t[0] for t in add_actions.values() if t])
        self.assertNotIn("词汇库", [a.text() for a in add_actions])

    def test_生词本分组可加入可移除(self):
        self._select(self.voc.id)
        _, add_actions, _, act_remove = self.dlg._build_word_menu(["Banana"])
        self.assertTrue(act_remove.isEnabled())
        voc_action = next(a for a in add_actions
                          if add_actions[a] and add_actions[a][0] == self.voc.id)
        self.assertTrue(voc_action.isEnabled())

    def test_底部无彻底删除与清空按钮(self):
        for name in ("_btn_delete", "_btn_clear"):
            self.assertFalse(hasattr(self.dlg, name), name)
        # 右键词表也不再有「彻底删除」
        menu, _, _, _ = self.dlg._build_word_menu(["Banana"])
        texts = [a.text() for a in menu.actions()]
        self.assertNotIn("彻底删除", texts)
        self.assertFalse(any("清空" in t for t in texts))

    def test_右键菜单切换属性项文字随状态变(self):
        self._select(self.lib.id)
        _, acts = self.dlg._build_group_menu(True)
        self.assertEqual(acts["kind"].text(), "设为生词本")
        self._select(self.voc.id)
        _, acts = self.dlg._build_group_menu(True)
        self.assertEqual(acts["kind"].text(), "设为词汇库")

    def test_左栏已无分组管理按钮(self):
        for name in ("_btn_new", "_btn_rename", "_btn_del",
                     "_btn_up", "_btn_down", "_btn_kind"):
            self.assertFalse(
                hasattr(self.dlg, name), f"左栏按钮 {name} 应已移除")

    def test_分组图标与提示区分两种属性(self):
        def item_of(gid):
            if self.dlg._set_mode(self.wb.group_kind(gid)):
                self.dlg.refresh()
            for i in range(self.dlg._group_list.count()):
                it = self.dlg._group_list.item(i)
                if it.data(Qt.ItemDataRole.UserRole) == gid:
                    return it
            self.fail(f"找不到分组 {gid}")

        # 切 tab 会重建列表项，先取出图片/提示，别持有跨 tab 的 QListWidgetItem
        lib_item = item_of(self.lib.id)
        light = lib_item.icon().pixmap(16, 16).toImage()
        lib_tip = lib_item.toolTip()
        # Android 风格：圆底取每个本自己的颜色，图标是白色书本。
        # 颜色是数据属性，不随主题变（换肤后仍同一张图）。注意 item_of
        # 切 tab 会重建列表项，data 必须在切走之前读。
        lib_color = lib_item.data(_COLOR_ROLE)
        voc_item = item_of(self.voc.id)
        voc_icon = voc_item.icon().pixmap(16, 16).toImage()
        voc_tip = voc_item.toolTip()
        voc_color = voc_item.data(_COLOR_ROLE)
        self.assertFalse(light.isNull())
        self.assertFalse(voc_icon.isNull())
        self.assertNotEqual(light, voc_icon)   # 叠书 ≠ 单本书
        self.assertIn("词汇库", lib_tip)
        self.assertIn("生词本", voc_tip)
        self.assertEqual(lib_color, self.lib.color)
        self.assertEqual(voc_color, self.voc.color)
        self.assertIn(lib_color, BOOK_COLORS)
        self.assertIn(voc_color, BOOK_COLORS)
        if self.dlg._set_mode(GROUP_KIND_LIBRARY):
            self.dlg.refresh()
        self.dlg._apply_qss("dark")
        dark = item_of(self.lib.id).icon().pixmap(16, 16).toImage()
        self.assertEqual(light, dark)

    def test_空白处右键只允许新建(self):
        _, acts = self.dlg._build_group_menu(False)
        self.assertTrue(acts["new"].isEnabled())
        self.assertEqual(acts["new"].text(), "新建生词本…")
        for key in ("rename", "delete", "kind", "up", "down"):
            self.assertFalse(acts[key].isEnabled(), key)

    def test_默认在生词本tab且只列生词本(self):
        self.assertEqual(self.dlg._mode_tabs.currentIndex(), 0)
        self.assertEqual(self.dlg._current_group, ALL_GROUPS)
        self.assertEqual(self.dlg._current_group_name(), "全部")
        shown = self._shown_groups()
        self.assertIn(ALL_GROUPS, shown)
        self.assertIn(self.voc.id, shown)
        self.assertNotIn(self.lib.id, shown)
        # 「全部」只统计生词本词，词汇库的 Apple 不串进来
        self.assertEqual(self._shown_words(), ["Banana"])

    def test_切到词汇库tab默认全部且只列词汇库(self):
        self.dlg._mode_tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.assertEqual(self.dlg._current_group, ALL_GROUPS)
        shown = self._shown_groups()
        self.assertIn(ALL_GROUPS, shown)
        self.assertIn(self.lib.id, shown)
        self.assertNotIn(self.voc.id, shown)
        self.assertEqual(self._shown_words(), ["Apple"])
        self.assertIn("共 1 个词汇", self.dlg._count_label.text())
        self.assertNotIn("生词", self.dlg._count_label.text())

    def test_切tab会清掉上一个tab的搜索词(self):
        self.dlg._search.setText("Banana")
        self.dlg._mode_tabs.setCurrentIndex(1)
        self.app.processEvents()
        self.assertEqual(self.dlg._search.text(), "")
        self.assertEqual(self._shown_words(), ["Apple"])

    def test_词汇库tab右键新建被禁用(self):
        self.dlg._mode_tabs.setCurrentIndex(1)
        _, acts = self.dlg._build_group_menu(False)
        self.assertFalse(acts["new"].isEnabled())
        self.assertIn("导入", acts["new"].toolTip())
        self.assertIn("切换", acts["new"].toolTip())
        self.dlg._new_group()          # 兜底：即使被调用也不建库
        self.assertEqual(len(self.wb.groups()), 3)   # 默认 + 词汇库 + 生词本

    def test_新建只建生词本(self):
        with patch("tinydict.ui.wordbook_dialog.NewGroupDialog.prompt",
                   return_value=("新本", GROUP_KIND_LIBRARY)) as prompt:
            self.dlg._new_group()
        self.assertFalse(prompt.call_args.kwargs["allow_kind_change"])
        g = next(g for g in self.wb.groups() if g.name == "新本")
        self.assertEqual(g.kind, GROUP_KIND_VOCAB)
        self.assertIn(g.id, self._shown_groups())

    def test_切换属性后自动跳到对应tab并保持选中(self):
        self._select(self.voc.id)
        self.assertEqual(self.dlg._mode_tabs.currentIndex(), 0)
        self.dlg._toggle_group_kind()
        self.assertEqual(self.dlg._mode_tabs.currentIndex(), 1)
        self.assertEqual(self.dlg._current_group, self.voc.id)
        self.assertIn(self.voc.id, self._shown_groups())
        self.dlg._toggle_group_kind()
        self.assertEqual(self.dlg._mode_tabs.currentIndex(), 0)
        self.assertEqual(self.dlg._current_group, self.voc.id)

    def test_排序只影响当前tab内的单词本(self):
        voc2 = self.wb.add_group("第二本")
        self.dlg.refresh()
        self._select(voc2.id)
        self.dlg._move_group(-1)
        names = [g.name for g in self.wb.groups()]
        self.assertLess(names.index("第二本"), names.index("生词本"))
        self.assertEqual(names.index("词汇库"), 1)   # 另一个 tab 的顺序不动

    def test_右键目标是被点项而非旧选中项(self):
        self._select(self.lib.id)
        if self.dlg._set_mode(GROUP_KIND_VOCAB):   # 生词本项在生词本 tab
            self.dlg.refresh()
        seen = {}

        class _StubMenu:
            def exec(self, *args, **kwargs):  # noqa: ARG002
                return None

        def fake_build(on_item):
            seen["on_item"] = on_item
            return _StubMenu(), {}

        original = self.dlg._build_group_menu
        self.dlg._build_group_menu = fake_build
        try:
            row = next(
                i for i in range(self.dlg._group_list.count())
                if self.dlg._group_list.item(i).data(
                    Qt.ItemDataRole.UserRole) == self.voc.id)
            rect = self.dlg._group_list.visualItemRect(
                self.dlg._group_list.item(row))
            self.dlg._group_menu(rect.center())
            self.assertEqual(self.dlg._current_group, self.voc.id)
            self.assertTrue(seen["on_item"])
        finally:
            self.dlg._build_group_menu = original

    def test_切换属性后锁定状态跟着变(self):
        self._select(self.voc.id)
        _, add_actions, _, act_remove = self.dlg._build_word_menu(["Banana"])
        voc_action = next(a for a in add_actions
                          if add_actions[a] and add_actions[a][0] == self.voc.id)
        self.assertTrue(voc_action.isEnabled())
        self.assertTrue(act_remove.isEnabled())
        self.dlg._toggle_group_kind()       # 生词本 → 词汇库
        self.app.processEvents()
        self.assertTrue(self.wb.is_library_group(self.voc.id))
        _, add_actions, _, act_remove = self.dlg._build_word_menu(["Banana"])
        self.assertNotIn(self.voc.id,
                         [t[0] for t in add_actions.values() if t])
        self.assertFalse(act_remove.isEnabled())

    def test_底部已无增删相关按钮(self):
        for name in ("_btn_add_to", "_btn_remove_from",
                     "_btn_delete", "_btn_clear"):
            self.assertFalse(hasattr(self.dlg, name), name)

    def test_加入到生词本是词表菜单里的真实子菜单(self):
        self._select(self.voc.id)
        menu, add_actions, _, act_remove = self.dlg._build_word_menu(["Banana"])
        submenus = [a.menu() for a in menu.actions() if a.menu() is not None]
        self.assertEqual(len(submenus), 1)
        self.assertEqual(submenus[0].title(), "加入到生词本")
        targets = [t for t in add_actions.values() if t is not None]
        self.assertIn((self.voc.id, "生词本"), targets)
        self.assertNotIn((self.lib.id, "词汇库"), targets)
        self.assertNotIn("词汇库", [a.text() for a in add_actions])
        self.assertIn(None, add_actions.values())   # 新建生词本…
        self.assertTrue(act_remove.isEnabled())

    def test_从分组移除需要二次确认(self):
        self._select(self.voc.id)
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.No):
            self.dlg._remove_from_group(["Banana"])
        self.assertIn("生词本", self.wb.groups_of("Banana"))

        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.Yes):
            self.dlg._remove_from_group(["Banana"])
        self.assertTrue(self.wb.has("Banana"))
        self.assertNotIn("生词本", self.wb.groups_of("Banana"))
        self.assertIn("默认生词本", self.wb.groups_of("Banana"))

    def test_词汇库移除连确认框都不弹(self):
        self._select(self.lib.id)
        with patch.object(QMessageBox, "question") as asked:
            self.dlg._remove_from_group(["Apple"])
        asked.assert_not_called()
        self.assertEqual(self.wb.groups_of("Apple"), ["词汇库"])

    def test_删除单词本只有单一确认框(self):
        self._select(self.voc.id)
        with patch.object(QMessageBox, "question",
                          return_value=QMessageBox.StandardButton.No) as asked:
            self.dlg._delete_group()
        asked.assert_called_once()
        self.assertIn("删除单词本", asked.call_args[0][1])
        self.assertIn("生词本", self.wb.groups_of("Banana"))

        # 没有「仅删除 / 同时删除生词」这种多按钮对话框；确认后直接删词，
        # 不再塞回默认生词本
        with patch.object(QMessageBox, "exec") as box_exec:
            with patch.object(QMessageBox, "question",
                              return_value=QMessageBox.StandardButton.Yes):
                self.dlg._delete_group()
        box_exec.assert_not_called()
        self.assertFalse(self.wb.has("Banana"))
        self.assertEqual(self.wb.groups_of("Banana"), [])

    def test_词表右键目标是被点词(self):
        self._select(self.voc.id)
        self.wb.add("Cherry", self.voc.id)
        self.dlg.refresh()
        self.dlg._word_list.setCurrentRow(0)
        seen = {}

        class _StubMenu:
            def exec(self, *args, **kwargs):  # noqa: ARG002
                return None

        def fake_build(words):
            seen["words"] = words
            return _StubMenu(), {}, None, None

        original = self.dlg._build_word_menu
        self.dlg._build_word_menu = fake_build
        try:
            item = self.dlg._word_list.item(1)
            expected = item.data(Qt.ItemDataRole.UserRole)
            rect = self.dlg._word_list.visualItemRect(item)
            self.dlg._word_menu(rect.center())
            self.assertEqual(seen["words"], [expected])
        finally:
            self.dlg._build_word_menu = original


if __name__ == "__main__":
    unittest.main(verbosity=2)
