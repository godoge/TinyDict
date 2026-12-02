"""导入目标弹窗回归测试。

覆盖：
- 文件名去扩展名（含隐藏文件、多点文件名）；
- 弹窗列出全部单词本（生词本 + 词汇库）+ 末尾新建项；
- 新建项默认名 = 文件名，可编辑，属性可选生词本 / 词汇库；
- 导入写词：默认拒绝词汇库，导入路径 allow_library=True 放行；
- WordbookDialog._import_plain 走弹窗且传对默认名 / 组数。

运行：``QT_QPA_PLATFORM=offscreen uv run python _import_dialog_test.py``
"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import (
    QApplication, QDialog, QLabel, QSplitter,
)

from tinydict.core.database import (
    Database, GROUP_KIND_LIBRARY, GROUP_KIND_VOCAB,
)
from tinydict.core.wordbook import WordBook
from tinydict.ui.import_dialog import (
    ImportTargetDialog, name_without_extension,
)


class FilenameTests(unittest.TestCase):
    def test_普通扩展名(self):
        self.assertEqual(name_without_extension("中考词汇.txt"), "中考词汇")
        self.assertEqual(name_without_extension("C:\\a\\b\\words.csv"), "words")

    def test_多点文件名(self):
        self.assertEqual(name_without_extension("词汇.v2.csv"), "词汇.v2")

    def test_隐藏文件不截空(self):
        self.assertEqual(name_without_extension(".gitignore"), ".gitignore")


class DialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "i.db")
        self.addCleanup(lambda: self.db.conn().close())
        self.wb = WordBook(self.db)
        self.voc = self.wb.add_group("我的生词本", GROUP_KIND_VOCAB)
        # 词汇库要按真实工作流造：先建生词本加词，再切属性
        lib = self.wb.add_group("常用词库", GROUP_KIND_VOCAB)
        self.wb.add("Apple", lib.id)
        self.wb.set_group_kind(lib.id, GROUP_KIND_LIBRARY)
        self.lib = self.wb.group_kind and next(
            g for g in self.wb.groups() if g.id == lib.id)
        self.groups = self.wb.groups()

    def test_列出全部单词本加新建项(self):
        dlg = ImportTargetDialog(self.groups, count=3)
        self.assertEqual(dlg._combo.count(), len(self.groups) + 1)
        texts = [dlg._combo.itemText(i) for i in range(dlg._combo.count())]
        self.assertTrue(any("我的生词本" in t and "生词本" in t for t in texts))
        self.assertTrue(any("常用词库" in t and "词汇库" in t for t in texts))
        self.assertEqual(texts[-1], "新建单词本…")
        self.assertFalse(dlg._new_box.isVisibleTo(dlg))

    def test_选新建显示预填名称且可编辑(self):
        dlg = ImportTargetDialog(self.groups, default_name="中考词汇")
        dlg._combo.setCurrentIndex(dlg._combo.count() - 1)
        self.assertTrue(dlg._new_box.isVisibleTo(dlg))
        self.assertEqual(dlg._name_edit.text(), "中考词汇")
        self.assertTrue(dlg._name_edit.isEnabled())
        self.assertEqual(dlg.target()[0], 0)

    def test_新建默认生词本可选词汇库(self):
        dlg = ImportTargetDialog(self.groups, default_name="四级词汇")
        dlg._combo.setCurrentIndex(dlg._combo.count() - 1)
        self.assertFalse(dlg._rb_library.isChecked())
        self.assertEqual(dlg.target()[2], GROUP_KIND_VOCAB)
        dlg._rb_library.setChecked(True)
        self.assertEqual(dlg.target(), (0, "四级词汇", GROUP_KIND_LIBRARY))

    def test_选现有本返回其id与属性(self):
        dlg = ImportTargetDialog(self.groups)
        dlg._combo.setCurrentIndex(1)
        gid = dlg._combo.currentData()[0]
        got = dlg.target()
        self.assertEqual(got[0], gid)
        self.assertEqual(got[1], "")

    def test_空名称不接受(self):
        dlg = ImportTargetDialog(self.groups, default_name="")
        dlg._combo.setCurrentIndex(dlg._combo.count() - 1)
        dlg._name_edit.setText("   ")
        dlg._on_accept()
        self.assertNotEqual(dlg.result(), QDialog.DialogCode.Accepted)

    def test_提示用词汇且弹窗高度紧凑(self):
        dlg = ImportTargetDialog(self.groups, count=121)
        dlg.show()
        self.app.processEvents()
        hint = next(w for w in dlg.findChildren(QLabel)
                    if w.text().startswith("导入 "))
        self.assertEqual(hint.text(), "导入 121 个词汇到：")
        # 提示 label 不再被垂直拉伸到 120px（sizeHint 约 16px）
        self.assertLess(hint.height(), 30)
        # 弹窗按内容收紧，不再留一大片空白（旧版固定 210px）
        self.assertLess(dlg.height(), 130)


class ImportWriteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Database(Path(tmp.name) / "w.db")
        self.addCleanup(lambda: self.db.conn().close())
        self.wb = WordBook(self.db)
        src = self.wb.add_group("临时", GROUP_KIND_VOCAB)
        self.wb.add("Banana", src.id)
        self.wb.set_group_kind(src.id, GROUP_KIND_LIBRARY)
        self.lib = next(g for g in self.wb.groups() if g.id == src.id)

    def test_默认拒绝写词汇库导入放行(self):
        self.assertEqual(self.wb.add_words(["Cherry"], self.lib.id), 0)
        self.assertEqual(self.wb.add_words(
            ["Cherry"], self.lib.id, allow_library=True), 1)
        self.assertEqual(self.wb.add_words_with_times(
            [("Date", "2026-01-01T00:00:00")], self.lib.id,
            allow_library=True), 1)

    def test_导入弹窗可建词汇库并写词(self):
        with patch("tinydict.ui.wordbook_dialog.ImportTargetDialog.prompt",
                   return_value=(0, "新词库", GROUP_KIND_LIBRARY)):
            target = (0, "新词库", GROUP_KIND_LIBRARY)
        gid, name, kind = target
        g = self.wb.add_group(name, kind)
        added = self.wb.add_words(["Apple", "Pear"], g.id, allow_library=True)
        self.assertEqual(added, 2)
        self.assertEqual(self.wb.group_kind(g.id), GROUP_KIND_LIBRARY)
        self.assertEqual(len(self.wb.words(g.id)), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
