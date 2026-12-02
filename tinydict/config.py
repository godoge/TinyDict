"""JSON 配置读写：全局快捷键、划词开关、关闭行为等。"""

import copy
import json
from pathlib import Path


class Config:
    # 默认配置：
    # - hotkey_show_hide : 唤起 / 隐藏主窗口（keyboard 库格式）
    # - hotkey_capture   : 屏幕划词取词
    # - capture_enabled  : 是否启用划词
    # - minimize_to_tray : 点关闭按钮时最小化到托盘（否则直接退出）
    # - fill_input_on_select : 点击左侧候选词条时，是否把该词条也填入搜索框
    #                         （关闭则只显示释义、不改变搜索框内容；默认关闭）
    # - offline_mode         : 强制离线。True 时拦截所有远程请求（仅可用词库自带
    #                         离线资源）；False 时允许词库按需在线获取资源。
    #                         默认关闭，因为部分词库（如 OALDPEX）可能需要在线发音/图片。
    # - wordbook_group_id    : 生词本窗口打开时默认定位到的分组 id（★ 下拉菜单里
    #                         会列出全部分组供勾选，此项仅影响生词本窗口的初始分组），
    #                         重启后保持上次选择；分组被删除时自动回退到默认生词本 1。
    # - theme                : 主题模式。"system" 跟随系统；"light" 浅色；"dark" 深色。
    # - history_enabled      : 是否记录查询历史（关闭后不再新增，已有记录保留）
    # - language             : 界面语言。"zh_CN" 简体中文（默认）；"en_US" 英文。
    #                          切换后需重启生效（见 i18n.restart_application）。
    # - entry_theme          : 词条页配色。"follow" 跟随应用主题（通用方案，
    #                          对所有词库一视同仁，不针对任何具体词库）；
    #                          "native" 保持词库原样，完全不干预；
    #                          "light" / "dark" 固定为浅色 / 深色。
    # - window_geometry      : 主窗口大小与位置的 base64（Qt saveGeometry 结果）。
    #                          空字符串表示首次启动，用代码里的默认尺寸。
    # - splitter_state       : 左栏（搜索/候选）与右栏（词条）比例的 base64
    #                          （Qt QSplitter.saveState 结果）；空则用默认比例。
    # - device_id            : 跨设备笔记同步用的稳定设备标识。首次启动生成一次，
    #                          之后写进每份笔记备份；导入端靠它判断「哪一端改过」。
    #                          不要用机器名：重装/改名会让它漂移。
    # - notes_visible        : 进入词条后，词条页下方的笔记面板是否展开（标题条上
    #                          的「显示笔记」勾选框可切换，重启后保持上次选择）。
    #                          欢迎页（还没有当前词条）不显示笔记面板，但此配置
    #                          值不变，进入第一个词条时据此恢复。
    DEFAULTS = {
        "hotkey_show_hide": "ctrl+alt+d",
        "hotkey_capture": "ctrl+alt+q",
        "capture_enabled": True,
        "minimize_to_tray": True,
        "fill_input_on_select": False,
        "offline_mode": False,
        "wordbook_group_id": 1,
        "history_enabled": True,
        "theme": "system",
        "entry_theme": "follow",
        "language": "zh_CN",
        "window_geometry": "",
        "splitter_state": "",
        "device_id": "",
        "notes_visible": True,
    }

    def __init__(self, path: Path):
        self._path = Path(path)
        self._data = copy.deepcopy(self.DEFAULTS)
        self.reload()

    def reload(self):
        """从磁盘加载配置并与默认值合并（未知键保留，缺失键补默认值）。"""
        if self._path.exists():
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self._data.update(loaded)
            except (OSError, json.JSONDecodeError):
                # 配置损坏时使用默认值，不中断启动
                pass

    def save(self):
        try:
            with open(self._path, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def __getitem__(self, key: str):
        return self._data.get(key, self.DEFAULTS.get(key))

    def __setitem__(self, key: str, value):
        self._data[key] = value

    def as_dict(self) -> dict:
        return dict(self._data)
