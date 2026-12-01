"""屏幕划词：最小化恢复 + 清除按钮显示回归测试（离屏运行）。

覆盖两个真实 bug：
1. 窗口最小化到任务栏后，划词取词应主动恢复窗口（show() 无效，须 showNormal）；
2. 划词填入搜索框后，QLineEdit 自带的清除按钮应亮起
   （旧实现用 blockSignals 抑制联想刷新，导致 textChanged 不发、按钮不亮）。

同时验证：程序化填词不触发联想刷新（方向键高亮不被冲掉），
以及手动输入仍能正常触发联想。
"""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import sys
import tempfile
import unittest

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QToolButton  # noqa: E402

from tinydict import i18n  # noqa: E402
from tinydict.config import Config  # noqa: E402
from tinydict.core.database import Database  # noqa: E402
from tinydict.core.notes import Notes  # noqa: E402
from tinydict.ui.main_window import MainWindow  # noqa: E402

sys.path.insert(0, os.path.dirname(__file__))
import importlib.util  # noqa: E402
_spec = importlib.util.spec_from_file_location(
    "_capture_window_stubs", os.path.join(os.path.dirname(__file__),
                                          "_entry_header_test.py"))
_stubs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_stubs)


def clear_button_visible(edit):
    btns = edit.findChildren(QToolButton)
    return bool(btns) and btns[0].isVisible()


class CaptureWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv)

    def setUp(self):
        i18n.set_language("zh_CN")
        self.tmp = tempfile.mkdtemp(prefix="tdcapwin_")
        cfg = Config(os.path.join(self.tmp, "cfg.json"))
        self.win = MainWindow(_stubs.StubService(), cfg, _stubs.StubWordbook(),
                              notes=Notes(Database(":memory:"), "test-pc"))
        self.win.show()
        self.app.processEvents()

    def tearDown(self):
        self.win.close()
        self.app.processEvents()

    def test_最小化后划词主动恢复窗口(self):
        w = self.win
        w.showMinimized()
        self.app.processEvents()
        self.assertTrue(w.isMinimized(), "前置条件：窗口确实已最小化")

        w.bring_up_and_lookup("Apple")
        self.app.processEvents()
        self.assertFalse(w.isMinimized(), "划词后窗口仍最小化，没被唤起")
        self.assertEqual(w.windowState(), Qt.WindowState.WindowNoState)
        self.assertEqual(w.search_edit.text(), "Apple")

    def test_划词填入后清除按钮亮起(self):
        w = self.win
        self.assertFalse(clear_button_visible(w.search_edit))
        w.bring_up_and_lookup("Apple")
        self.app.processEvents()
        self.assertEqual(w.search_edit.text(), "Apple")
        self.assertTrue(clear_button_visible(w.search_edit),
                        "划词填入后清除按钮没出现")

    def test_最小化划词后清除按钮同样亮起(self):
        w = self.win
        w.showMinimized()
        self.app.processEvents()
        w.bring_up_and_lookup("Apple")
        self.app.processEvents()
        self.assertFalse(w.isMinimized())
        self.assertTrue(clear_button_visible(w.search_edit))

    def test_程序化填词不触发联想刷新_手动输入仍触发(self):
        w = self.win
        # 程序化填入：抑制联想刷新（_refresh_suggestions 未被调用）
        calls = []
        orig = w._refresh_suggestions
        w._refresh_suggestions = lambda: calls.append(1)
        try:
            w._set_search_text("Apple")
            self.app.processEvents()
            self.assertEqual(calls, [], "程序化填词不该触发联想刷新")
            # 手动 textChanged 照常启动 timer → 联想刷新
            w._suggest_timer.timeout.emit()
            self.assertEqual(len(calls), 1)
        finally:
            w._refresh_suggestions = orig
            w._suggest_timer.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
