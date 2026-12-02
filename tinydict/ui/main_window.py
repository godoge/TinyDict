"""主窗口：搜索 / 建议列表 / 词条渲染（QWebEngineView）/ 历史导航 / 生词星标 / 置顶。"""

import html as _html
import json
import os
import re as _re
import sys
from pathlib import Path

from PySide6.QtGui import (
    QClipboard, QColor, QDesktopServices, QFontMetrics, QGuiApplication,
    QPainter,
)
from PySide6.QtCore import QByteArray, QEvent, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QSizePolicy, QSplitter, QStatusBar, QTabBar, QTextEdit, QToolButton,
    QVBoxLayout, QWidget,
)
from PySide6.QtWebEngineCore import (
    QWebEnginePage, QWebEngineProfile, QWebEngineSettings,
    QWebEngineUrlRequestInterceptor,
)
from PySide6.QtWebEngineWidgets import QWebEngineView
from urllib.parse import unquote

from ..core.query import DictionaryService, EntryResult
from ..core.wordbook import (
    DEFAULT_GROUP_ID, GROUP_KIND_LIBRARY, GROUP_KIND_VOCAB, WordBook,
)
from ..core.history import HistoryBook, display_text
from ..core.database import Database
from ..core.notes import Notes
from ..core import dict_config
from .. import __version__
from ..config import Config
from ..i18n import _, get_language, restart_application
from . import theme as _theme
from .icons import nav_icon, note_dot_icon, star_icon
from .about_dialog import AboutDialog, RELEASES_URL, REPO_URL
from .dict_manager_dialog import DictManagerDialog
from .group_dialog import NewGroupDialog
from .history_dialog import HistoryDialog
from .resource_inliner import inline_resources
from .scheme_handler import MdxSchemeHandler
from .settings_dialog import SettingsDialog
from .wordbook_dialog import WordbookDialog


# 候选列表里「当前输入词」这条自建词条的标记 role。
# UserRole 存真正的词（点击 / 回车都取它），这个 role 只存 bool，
# 用来区分「词库给出的联想词」与「用户自己输入的、词库未必收录的词」。
_VIRTUAL_ENTRY_ROLE = int(Qt.ItemDataRole.UserRole) + 1

# 固定词条标题条的厚度：单行结构（词形 + 右侧工具胶囊）。
# 写死并配合 _view 的 Expanding 策略，收录 / 未收录 / 笔记开合 / 窗口缩放
# 都不会把它撑高或压矮。52px 给圆角胶囊留出上下呼吸空间。
# 两行固定标题条：第一行词形 + 工具胶囊，第二行词汇库胶囊。
# 两行都在同一条底部分隔线之上，词典内容从分隔线下方才开始。
# 固定高度：收录 / 未收录 / 有无胶囊 / 笔记开合 / 缩放都不让标题条跳变。
_ENTRY_HEADER_HEIGHT = 76


def _esc(s: str) -> str:
    return _html.escape(s or "")


def _copy_text(text: str):
    """把字符串放进系统剪贴板。"""
    QGuiApplication.clipboard().setText(text)


def _open_url(url: str):
    """用系统默认浏览器打开 URL。"""
    QDesktopServices.openUrl(QUrl(url))


# ----------------------------------------------------------------------
# 主题诊断日志（默认关闭）：设置环境变量 TINYDICT_DEBUG_THEME=1 开启。
# 词条页每次校正配色时，把页面明暗状态追加写入日志文件，用于排查
# 「某些词库首次正确、切换词条后主题反了」这类只在真实环境出现的时序
# 问题。日志路径可用 TINYDICT_DEBUG_THEME_LOG 覆盖，默认写在当前目录。
# ----------------------------------------------------------------------

_THEME_DEBUG = os.environ.get("TINYDICT_DEBUG_THEME", "").strip() not in (
    "", "0", "false")
_THEME_DEBUG_LOG = Path(
    os.environ.get("TINYDICT_DEBUG_THEME_LOG")
    or Path.cwd() / "tinydict_theme_debug.log")


def _theme_debug_log(line: str):
    """追加一行主题诊断日志；写失败静默忽略（诊断不能影响主功能）。"""
    try:
        with open(_THEME_DEBUG_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


# 主题诊断探针：词条渲染后由 Python 侧定时执行，取页面明暗全貌。
# 关注四组信号：html 上的滤镜类、body/卡片的背景与文字色、词库主题类
# （通用地取 .dict-section-all 这类内容容器，仅作观测样本，不参与决策）、
# 词库主题环境（dark_mode 变量 / applyTheme / matchMedia 结果）。
_THEME_PROBE_JS = (
    "JSON.stringify({"
    "dt:(window.__sdT0?Date.now()-window.__sdT0:-1),"
    "href:location.href.slice(0,60),"
    "tgt:String(window.__sdEntryTarget),"
    "inv:document.documentElement.classList.contains('sd-invert'),"
    "htmlCls:document.documentElement.className.slice(0,80),"
    "bodyBg:getComputedStyle(document.body).backgroundColor,"
    "bodyColor:getComputedStyle(document.body).color,"
    "tldDark:document.body?document.body.classList.contains('tld-dark'):null,"
    "card:(function(){var e=document.querySelector('.dict-section-all');"
    "return e?{bg:getComputedStyle(e).backgroundColor,"
    "color:getComputedStyle(e).color,"
    "tld:e.classList.contains('tld-dark')}:null;})(),"
    "darkMode:('dark_mode' in window)?String(window.dark_mode):'x',"
    "applyFn:typeof window.applyTheme,"
    "applyCur:typeof window.applyCurrentDarkTheme,"
    "mq:(window.matchMedia?String("
    "window.matchMedia('(prefers-color-scheme: dark)').matches):null),"
    "dictDark:(document.querySelector(\"[data-theme='dark']\")?true:false)"
    "})"
)


def _esc_js(s: str) -> str:
    """把任意字符串转成 JS 可直接嵌入的字符串字面量（含引号）。

    用 JSON 编码自动处理反斜杠、引号、换行、制表符等所有转义，
    返回的结果可以直接写进 JS 代码里当作一个完整字符串。
    """
    import json as _json
    return _json.dumps(s)   # 带引号，例如 "body{color:#d4d4d4;}"


def _theme_seed(theme_mode: str, entry_target: str = "native") -> str:
    """把本次渲染使用的主题模式与词条页目标明暗写进页面。

    主题必须随 HTML 一起传递，不能写死在注入脚本的源码里：
    注入脚本只在 DictPage 构造时安装一次，若把模式烘焙进脚本源码，
    切换主题后每个新文档仍会按旧模式执行（表现为窗口变浅了、词条页
    却还是深色）；而脚本集合的改动是异步同步到渲染进程的，运行时
    反复增删脚本还会出现"新文档根本没拿到脚本"的竞态。

    这里只种下两个变量，不调用任何词库函数——词库自己的 applyTheme 在其
    脚本里才定义，<head> 处的种子时机它尚未就绪，提前调用无意义。真正
    应用主题由 DictPage 注入脚本在文档就绪后统一处理。

    entry_target 为 "native" 时表示不干预词条页（应用自生成的页面用，
    它们本来就带完整深浅 CSS）。
    """
    mode = _esc_js(theme_mode)
    target = _esc_js(entry_target)
    return (f"<script>window.__sdThemeMode={mode};"
            f"window.__sdEntryTarget={target};</script>")


def matchmedia_shim_js() -> str:
    """matchMedia 垫片：让词库脚本探测到的配色方案跟随本应用主题。

    Qt WebEngine 的 prefers-color-scheme 只认操作系统深浅色（meta
    color-scheme / QStyleHints.setColorScheme 均覆盖不了），而多数现代词库
    是用 matchMedia('(prefers-color-scheme: dark)') 决定是否套深色皮肤的。
    这里在 <head> 最早处重写 window.matchMedia：对包含 prefers-color-scheme
    的查询按 window.__sdThemeMode 求值，其它查询原样交给原生实现。
    不针对具体词库，对所有词库通用。
    """
    return (
        "(function(){"
        "if(!window.matchMedia)return;"
        "var orig=window.matchMedia.bind(window);"
        # 记录每个 prefers-color-scheme 媒体查询的当前 matches 与其注册的
        # change 监听，便于主题切换时主动触发（见 __sdFireColorScheme）。
        "window.__sdMql=window.__sdMql||{};"
        "function fake(q,matches){"
        "var self={media:q,matches:matches,onchange:null,listeners:[],"
        "addEventListener:function(t,cb){"
        "if(t==='change'&&typeof cb==='function')self.listeners.push(cb);},"
        "removeEventListener:function(t,cb){"
        "if(t==='change'){var i=self.listeners.indexOf(cb);"
        "if(i>=0)self.listeners.splice(i,1);}},"
        "addListener:function(cb){self.addEventListener('change',cb);},"
        "removeListener:function(cb){self.removeEventListener('change',cb);},"
        "dispatchEvent:function(){return false;}};"
        "return self;}"
        "window.matchMedia=function(q){"
        "var s=String(q||'');"
        "var m=s.match(/prefers-color-scheme\\s*:\\s*(dark|light)/i);"
        "if(!m)return orig(s);"
        "var want=m[1].toLowerCase();"
        "var mode=window.__sdThemeMode||'light';"
        "var rest=s.replace(/prefers-color-scheme\\s*:\\s*(dark|light)/i,'');"
        # 与主题一致：仅含 prefers-color-scheme 一个条件时按应用主题求值；
        # 还与其它条件组合（如 max-width）时交原生求值。
        "if(/[\\w-]\\s*:/.test(rest))return orig(s);"
        "var key=s.trim();"
        "var matches=(want===mode);"
        "if(!window.__sdMql[key])window.__sdMql[key]=fake(key,matches);"
        "window.__sdMql[key].matches=matches;"
        "return window.__sdMql[key];"
        "};"
        # 主题切换时由 entry_theme_js 调用：重新计算各媒体查询的 matches，
        # 并触发词库注册的 change 监听（如 OALDPEX 通过 matchMedia 的 change
        # 事件把 data-theme 在 dark/light 间切换），让词库自带深色随应用主题
        # 实时跟随，而不是被统一反色覆盖。
        "window.__sdFireColorScheme=function(){"
        "var reg=window.__sdMql;if(!reg)return;"
        "var mode=window.__sdThemeMode||'light';"
        "for(var q in reg){var e=reg[q];"
        "var want=/dark/i.test(q)?'dark':'light';"
        "var m2=(want===mode);e.matches=m2;"
        "if(typeof e.onchange==='function'){try{e.onchange({matches:m2,media:q});}catch(_){}}"
        "for(var i=0;i<e.listeners.length;i++){"
        "try{e.listeners[i]({matches:m2,media:q});}catch(_){}}}"
        "};"
        "})();"
    )


def entry_theme_js() -> str:
    """生成「通用」词条页配色脚本——对所有词库执行完全相同的逻辑。

    设计原则：不出现任何词库名，不注入高特异性 !important 覆盖（那会
    压平词库自带的配色/背景/排版，表现为词条页「变样」）。流程只有三步：

    1) 目标为 native → 直接收工，词条页保持词库原样，一个字节都不改；
    2) 若词库自己暴露了 window.applyTheme，就用它的原生实现切到目标
       明暗（这是保真度最高的路径，外观完全是词库自己的设计）；
    3) 实测页面整体明暗，若与目标不一致，才给 <html> 加上 sd-invert
       类启用通用反色滤镜——明暗对调但保留配色关系与排版。这一步对
       所有词库一视同仁，是静态词库（无主题系统）的兜底。

    目标不写死进脚本源码：真正的目标来自每次渲染都重新携带的 HTML 种子
    window.__sdEntryTarget，切换主题后新文档会自动按新目标执行。

    本脚本随 HTML 内联，而不是用 QWebEngineScript 注入：实测注入脚本在
    反复 setHtml 的页面上存在"新文档拿不到脚本"的竞态（表现为同一词条
    第一次配色正确、切回来就变浅），内联脚本随文档解析执行，必然生效。
    """
    return (
        "(function(){"
        "window.__sdT0=Date.now();"
        # 解析一个 CSS 颜色的明暗；透明（alpha<0.5）返回 null 表示"看不出来"
        "function sdIsDark(c){"
        "var m=/rgba?\\(([^)]+)\\)/i.exec(String(c||''));"
        "if(!m)return null;"
        "var p=m[1].split(',');"
        "var a=p.length>3?(parseFloat(p[3])||0):1;"
        "if(a<0.5)return null;"
        "var r=parseFloat(p[0])||0,g=parseFloat(p[1])||0,b=parseFloat(p[2])||0;"
        "return (0.299*r+0.587*g+0.114*b)<128;"
        "}"
        "function sdPageIsDark(){"
        "try{"
        # 1) 词库自带深色的最可靠信号：显式声明了深色主题。OALDPEX 等把深色
        #    设在内容容器的 data-theme（而非 body），仅测 body 会漏判；命中即视为深色。
        "if(document.querySelector("
        "'[data-theme=\"dark\"],[data-color-scheme=\"dark\"],"
        "[data-darkreader-scheme=\"dark\"]'))return true;"
        "var de=document.documentElement;"
        "var deCls=de&&de.className?String(de.className).toLowerCase():'';"
        "var bdCls=document.body&&document.body.className?"
        "String(document.body.className).toLowerCase():'';"
        "if(/\\b(dark|night|black)\\b/.test(deCls+bdCls))return true;"
        # 2) 视口中心点自下而上找第一个非透明背景（用户真正看到的画布色）。
        "var cx=Math.floor((window.innerWidth||800)/2);"
        "var cy=Math.floor((window.innerHeight||600)/2);"
        "var el=document.elementFromPoint(cx,cy);"
        "while(el&&el!==document.documentElement){"
        "var bg=sdIsDark(getComputedStyle(el).backgroundColor);"
        "if(bg!==null)return bg;"
        "el=el.parentElement;}"
        "var dh=sdIsDark(getComputedStyle(de).backgroundColor);"
        "if(dh!==null)return dh;"
        "var db=sdIsDark(getComputedStyle(document.body).backgroundColor);"
        "if(db!==null)return db;"
        # 3) 背景全透明：看点中心正文色——浅色文字压在深色画布上即视为深色，
        #    否则按浅色处理（此时画布由 Qt 提供，翻后正好白字压在深色画布上）。
        "var te=document.elementFromPoint(cx,cy);"
        "var tc=sdIsDark(getComputedStyle(te||document.body).color);"
        "if(tc===true)return false;"
        "if(tc===false)return true;"
        "}catch(e){}"
        "return false;"
        "}"
        "var last=null;var applied=false;"
        "function sdApplyEntryTheme(force){"
        "var r=document.documentElement;"
        "if(!r)return;"
        "var t=window.__sdEntryTarget||'native';"
        "if(t==='native'){"
        "if(last!=='native'){last='native';r.classList.remove('sd-invert');}"
        "return;}"
        # 触发词库通过 matchMedia 注册的 change 监听（如 OALDPEX 据此把
        # data-theme 在 dark/light 间切换），让词库自带深色随应用主题实时
        # 跟随，而不是被统一反色覆盖。
        "if(window.__sdFireColorScheme){window.__sdFireColorScheme();}"
        # 词库自带主题函数：每个文档只调用一次（force 除外）。
        # 老实现每次复查都调用，遇到 toggle 型实现会被反复翻转，
        # 最终明暗取决于调用次数的奇偶——这正是「切回某个词条后主题
        # 反过来」的一类成因。
        "if((!applied||force)&&typeof window.applyTheme==='function'){"
        "applied=true;"
        "try{window.applyTheme(t);}catch(e){}"
        "}"
        "var want=(t==='dark');"
        "var need=(sdPageIsDark()!==want);"
        # 结论没变就一个字节都不动：既避免与词库自身的 MutationObserver
        # 互相触发，也保证本函数幂等（重复执行结果完全一致）。
        "if(need===last)return;"
        "last=need;"
        "if(need){r.classList.add('sd-invert');}"
        "else{r.classList.remove('sd-invert');}"
        "}"
        "window.__sdApplyEntryTheme=function(force){"
        "last=null;sdApplyEntryTheme(!!force);};"
        "function sdSchedule(){"
        "sdApplyEntryTheme();"
        # 词库脚本与样式表常常是异步就绪的（外链 CSS/JS、延迟注入的
        # 主题类），而词条容器要到 1200ms 才揭幕；复查点必须覆盖到
        # 揭幕之后，否则用户看到的是过期结论。
        "[0,80,300,800,1500,3000].forEach(function(ms){"
        "setTimeout(function(){sdApplyEntryTheme();},ms);});"
        # 所有资源加载完毕后再校正一次：此时词库自己的脚本一定已执行
        "window.addEventListener('load',function(){"
        "sdApplyEntryTheme();"
        "setTimeout(function(){sdApplyEntryTheme();},200);"
        "setTimeout(function(){sdApplyEntryTheme();},800);});"
        # 长期观察：无论词库在什么时候改动 DOM/class（延迟注入暗色样式、
        # 点开折叠区后重排等），都重新校正一次。debounce 合并，且结论
        # 不变时不碰 DOM，因此不会自激震荡。
        "if(typeof MutationObserver!=='undefined'){"
        "var pending=false;"
        "var mo=new MutationObserver(function(){"
        "if(pending)return;pending=true;"
        "setTimeout(function(){pending=false;sdApplyEntryTheme();},80);});"
        "try{mo.observe(document.documentElement,{childList:true,"
        "subtree:true,attributes:true,"
        "attributeFilter:['class','style']});}catch(e){}"
        "}"
        "}"
        "if(document.readyState!=='loading'){sdSchedule();}"
        "else{document.addEventListener('DOMContentLoaded',sdSchedule);}"
        "})();"
    )


def _page(inner: str, theme_mode: str = "light", *,
          hide_headword: bool = True) -> str:
    """组装完整 HTML 页面：注入默认 CSS + 主题种子 + 尾部脚本。

    这里的默认 CSS 仅用于应用「自己生成」的页面（欢迎页 / 未找到 /
    加载中 / 纯文本词条模板）——它们已有完整的深浅两套样式，因此词条页
    目标恒为 "native"（不干预）。真实词库词条的明暗由通用方案处理
    （见 entry_page / DictPage 注入脚本）。

    hide_headword=True 时隐藏自生成页面里的 .sd-headword：词形已由上方
    固定的 Qt 标题条统一展示，避免收录页 / 未收录页出现两行重复标题。
    HTML 里的词形仍保留，供复制、测试和无障碍读取使用。
    """
    css = _theme.entry_css(theme_mode)
    if hide_headword:
        css += "\n.sd-headword{display:none;}\n"
    return (
        "<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
        f"<style>{css}</style>{_theme_seed(theme_mode, 'native')}</head>"
        f"<body>{inner}</body></html>"
        + _ENTRY_TAIL_SCRIPT
    )


# 词条内容尾部统一注入的脚本：
#   1) 等待脚本执行完后再显示页面，消除「首帧原始 HTML → 脚本改布局」的闪烁；
#   2) 把未指定 type 的 <button> 强制设为 type="button"，避免默认 submit 行为；
#   3) 拦截 entry:// / mdx:// 词条链接与词条表单的点击/提交，改为设置
#      location.hash（片段变化不会触达主帧导航，从而不会让词条页变空白），
#      Python 端监听 urlChanged 解析片段后查词。这是绕开「注册自定义 scheme 后
#      acceptNavigationRequest 返回 False 仍无法取消主帧导航、导致空白页」的可靠方案。
_ENTRY_TAIL_SCRIPT = (
    "<script>(function(){"
    "function s(){var e=document.getElementById('sd-entry');if(e)e.style.opacity='1';}"
    "if(document.readyState!=='loading')requestAnimationFrame(s);"
    "else document.addEventListener('DOMContentLoaded',function(){"
    "requestAnimationFrame(s);});"
    "setTimeout(s,1200);"
    "function sdWordFromHref(href){"
    "if(!href)return null;"
    "if(href.indexOf('entry://')===0){"
    "var e=href.slice(8).split('#')[0].split('?')[0];return decodeURIComponent(e);}"
    "if(href.indexOf('mdx://')===0){"
    "var p=href.slice(6);var sl=p.indexOf('/');p=sl>=0?p.slice(sl+1):p;"
    "p=p.split('?')[0].split('#')[0];if(p.indexOf('.')>=0)return null;"
    "return decodeURIComponent(p);}return null;}"
    "document.addEventListener('click',function(e){"
    "var b=e.target.closest('button');if(b){var t=b.getAttribute('type');if(t!=='button'&&t!=='reset')b.setAttribute('type','button');}"
    "var a=e.target.closest('a[href]');"
    "if(a){var w=sdWordFromHref(a.getAttribute('href'));"
    "if(w){e.preventDefault();location.hash='sdentry:'+encodeURIComponent(w);}}"
    "},true);"
    "document.addEventListener('submit',function(e){"
    "e.preventDefault();"
    "var f=e.target;var raw=f.getAttribute('action')||f.action||'';"
    "var w=sdWordFromHref(raw);"
    "if(w){location.hash='sdentry:'+encodeURIComponent(w);}"
    "return false;"
    "},true);"
    "})();</script>"
)


def _wrap_with_guard(html: str) -> str:
    """用初始不可见容器包裹词条，并注入尾部脚本（防表单提交/防闪烁）。

    无论词条是否包含 <script>，都必须注入 _ENTRY_TAIL_SCRIPT，
    否则 OALDPEX 等词库的配置按钮会因默认 submit 行为导致词条页变空白。
    """
    has_script = "<script" in html.lower()
    body_open = html.lower().find("<body")
    if body_open < 0:
        html = "<body>" + html + "</body>"
        body_open = 0
    gt = html.find(">", body_open)
    if has_script:
        html = html[:gt + 1] + '<div id="sd-entry" style="opacity:0">' + html[gt + 1:]
    else:
        html = html[:gt + 1] + '<div id="sd-entry">' + html[gt + 1:]
    body_close = html.lower().rfind("</body>")
    if body_close < 0:
        html = html + "</div>" + _ENTRY_TAIL_SCRIPT
    else:
        html = html[:body_close] + "</div>" + _ENTRY_TAIL_SCRIPT + html[body_close:]
    return html


def entry_page(raw_html: str, word: str, theme_mode: str = "light",
               entry_target: str = "native") -> str:
    """把 MDX 词条内容包装为完整 HTML 文档。

    - 词条本身带样式（<link>/<style>）：原样使用，尊重词库排版；
    - 结构化但无样式：注入默认样式；
    - 纯文本词条：套默认词条模板。

    entry_target 是词条页的目标明暗（"light" / "dark" / "native"），
    由 theme.resolve_entry_theme() 从「词条页配色」设置解析而来。只有真实
    词库词条（自带样式的那种）才需要它；应用自生成的页面走 _page()，
    目标恒为 "native"。
    """
    s = (raw_html or "").strip()
    if not s:
        return _page(f'<div class="sd-headword">{_esc(word)}</div>'
                     f'<p class="sd-tip">（该词条内容为空）</p>',
                     theme_mode)
    lower = s.lower()
    head = lower[:400]
    if s.startswith("<") or "<html" in head or "<div" in head or "<table" in head:
        if "<link" not in lower and "<style" not in lower:
            # 无样式的结构化词条：用应用自带 CSS（已有深浅两套），不干预
            return _page(s, theme_mode)
        # 已带样式：内容已解码为 str（UTF-8）交给 WebEngine，
        # 清掉词条里原有的非 UTF-8 charset 声明以免乱码
        s = _re.sub(r"<meta[^>]*charset[^>]*>", "", s, flags=_re.I)
        # 通用滤镜：所有词库共用同一份 CSS，不含任何词库名或词库专有选择器。
        # 滤镜本身不生效，只有注入脚本实测到「页面明暗与目标不一致」时，
        # 才会给 <html> 加上 sd-invert 类启用它。
        filter_css = (
            f'<style id="sd-entry-filter">{_theme.entry_filter_css()}</style>')
        # 垫片必须早于词库自己的脚本：很多词库在加载时就用 matchMedia
        # 决定明暗，晚一步它们就按系统（而非本应用）的配色套皮肤了。
        shim = f"<script>{matchmedia_shim_js()}</script>"
        if "<head" in lower:
            # 用函数做替换，避免反向引用 \1 在 f-string 里被误解析
            s = _re.sub(
                r"(<head[^>]*>)",
                lambda m: (m.group(1) + '<meta charset="utf-8">'
                           + shim
                           + _theme_seed(theme_mode, entry_target)
                           + filter_css),
                s, count=1, flags=_re.I,
            )
        else:
            s = ("<!DOCTYPE html><html><head><meta charset=\"utf-8\">"
                 + shim
                 + _theme_seed(theme_mode, entry_target)
                 + filter_css + "</head>"
                 f"<body>{s}</body></html>")
        # 配色脚本内联在文档尾部：随解析执行，不依赖注入脚本的时序
        s = _wrap_with_guard(s)
        tail = f"<script>{entry_theme_js()}</script>"
        end = s.lower().rfind("</body>")
        return s[:end] + tail + s[end:] if end > 0 else s + tail
    return _page(
        f'<div class="sd-headword">{_esc(word)}</div>'
        f'<div class="sd-plain">{_esc(s)}</div>',
        theme_mode,
    )


def welcome_page(theme_mode: str = "light") -> str:
    if get_language() == "en_US":
        body = """
<div class="sd-welcome">
<h1>TinyDict</h1>
<p class="sd-tip">MDX dictionaries &middot; your wordbooks stay on this PC; lookups upload nothing</p>
<ul>
<li>Click <b>Dictionaries</b> at the top right to add <code>.mdx</code> files, or pick a
<b>dictionary folder</b> (all dictionaries inside are scanned) — ready to use instantly, no import</li>
<li>Type a word in the search box above and press Enter; the left list shows live suggestions</li>
<li>Click <b>★</b> in the toolbar beside the fixed entry title and tick the
<b>wordbook groups</b> to add the current entry to (you can add it to several),
then open <b>Wordbook</b> to review and organize by group
(a word can belong to multiple groups)</li>
<li><b>Pin window</b> keeps the window always on top; closing the window minimizes to the tray by default</li>
<li>Default global shortcuts: <code>Ctrl+Alt+D</code> show/hide window,
<code>Ctrl+Alt+Q</code> screen text capture (changeable in Settings)</li>
</ul>
</div>"""
    else:
        body = """
<div class="sd-welcome">
<h1>TinyDict</h1>
<p class="sd-tip">MDX 词典 &middot; 词库保存在本机，查词不上传任何内容</p>
<ul>
<li>点击右上角<b>「词库」</b>添加 <code>.mdx</code> 文件，或直接选择
<b>词库文件夹</b>（自动扫描其中全部词库）—— 即加即用，无需导入</li>
<li>在上方搜索框输入单词，回车查词，左侧列表为实时联想</li>
<li>点固定词条标题右侧的 <b>★</b> 弹出菜单，勾选要把当前词条加入的
<b>生词本</b>（可同时加入多个），点<b>「单词本」</b>按单词本查看与整理
（一个词可同时属于多个单词本）</li>
<li><b>「置顶窗口」</b>可让窗口常驻最前；关闭窗口默认最小化到系统托盘</li>
<li>默认全局快捷键：<code>Ctrl+Alt+D</code> 显示/隐藏窗口，
<code>Ctrl+Alt+Q</code> 屏幕划词取词（可在设置中修改）</li>
</ul>
</div>"""
    return _page(body, theme_mode, hide_headword=False)


def not_found_page(word: str, theme_mode: str = "light") -> str:
    if get_language() == "en_US":
        body = (
            f'<div class="sd-headword">{_esc(word)}</div>'
            '<div class="sd-notfound">'
            "<p><b>No entry found</b></p>"
            "<p>Suggestions:</p>"
            "<ul><li>Check the spelling (see the suggestions on the left)</li>"
            "<li>In Dictionaries, make sure the dictionary is enabled and Ready "
            "(newly added dictionaries are still loading in the background)</li></ul>"
            "<p>This entry still exists: click <b>★</b> in the toolbar beside "
            "the fixed title to save it to a wordbook, and you can open "
            "it again "
            "from there.</p>"
            "</div>"
        )
    else:
        body = (
            f'<div class="sd-headword">{_esc(word)}</div>'
            '<div class="sd-notfound">'
            "<p><b>没有找到该词条</b></p>"
            "<p>建议：</p>"
            "<ul><li>检查拼写（可参考左侧候选列表）</li>"
            "<li>在「词库」中确认词库已启用且状态为「就绪」"
            "（新添加的词库后台加载中，稍候即可查询）</li></ul>"
            "<p>这个词条仍然有效：点标题右侧的 <b>★</b> 即可收藏到生词本，"
            "之后在生词本里双击还能随时查回。</p>"
            "</div>"
        )
    return _page(body, theme_mode)


def loading_page(word: str, pending: int, theme_mode: str = "light") -> str:
    """仍有词库在后台加载时的占位页。

    词库挂载是异步的，加载期间直接显示「未找到词条」会误导用户
    （实际是还没查，而不是查不到）。这里明确告知状态，加载完成后
    MainWindow 会自动重新查询并替换本页。
    """
    n = max(1, int(pending))
    if get_language() == "en_US":
        body = (
            f'<div class="sd-headword">{_esc(word)}</div>'
            '<div class="sd-notfound">'
            f"<p><b>Still loading {n} dictionary(ies)…</b></p>"
            "<p>No match yet in the dictionaries loaded so far; "
            "it will re-query automatically when loading finishes.</p>"
            "</div>"
        )
    else:
        body = (
            f'<div class="sd-headword">{_esc(word)}</div>'
            '<div class="sd-notfound">'
            f"<p><b>还有 {n} 部词库正在加载…</b></p>"
            "<p>已加载完的词库里没有找到该词条，加载完成后会自动重新查询。</p>"
            "</div>"
        )
    return _page(body, theme_mode)


# ----------------------------------------------------------------------
# WebEngine 页面与离线拦截
# ----------------------------------------------------------------------

class OfflineBlocker(QWebEngineUrlRequestInterceptor):
    """按需拦截远程请求。

    offline_mode 为 True 时，拦截一切 http/https/ftp/ws/wss 请求，保证纯离线运行
    （仅可用词库自带离线资源）；为 False 时放行，允许词库按需在线获取资源。
    """

    REMOTE_SCHEMES = {"http", "https", "ftp", "ws", "wss"}

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self._config = config

    def interceptRequest(self, info):
        # 允许在线（默认）：不拦截任何请求
        if not self._config["offline_mode"]:
            return
        if info.requestUrl().scheme() not in self.REMOTE_SCHEMES:
            return
        # 必须调用 block(True) 才能真正中止请求。PySide6 该接口签名是
        # block(self, bool)，不带参会抛 TypeError；而旧版可能是无参 block()。
        # 这里两种写法都试，确保万无一失地拦下所有外网请求。
        for _call in (lambda: info.block(True), lambda: info.block()):
            try:
                _call()
                return
            except (TypeError, AttributeError):
                continue


# mdx:// 协议下需要拦截的资源文件扩展名（这些是子资源而非词条导航）
_MDX_RESOURCE_EXTS = {
    ".html", ".htm", ".css", ".js", ".json", ".xml",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".bmp", ".ico",
    ".ttf", ".otf", ".woff", ".woff2", ".eot",
    ".mp3", ".ogg", ".wav", ".spx", ".mp4",
    ".pdf", ".zip",
}


class DictPage(QWebEnginePage):
    """词条页面：接管 entry:// 与 mdx:// 导航（词库词条互链 / 相对链接）。

    发音链接不再走 sound:// 导航，而是由 resource_inliner 改写为
    href="#" + data-snd="mdx://<dict_id>/<file>" + onclick（原生 <audio> 播放）。
    """

    entryLink = Signal(str)

    def __init__(self, *args, theme_mode: str = "light", **kwargs):
        super().__init__(*args, **kwargs)
        self._theme_mode = theme_mode

    def set_theme_mode(self, mode: str, entry_target: str = "native"):
        """运行时切换主题模式（由 MainWindow._reapply_theme 调用）。

        更新页面里的两个种子并立即重新执行通用配色逻辑：后续渲染的词条
        HTML 自带新种子会按新目标执行，而"当前已加载"的页面则由这里直接
        触发一次，无需重新渲染。
        """
        self._theme_mode = mode
        # 传 true：允许再调用一次词库自带的主题函数（切换主题时需要它跟着切），
        # 并强制重算结论（last 缓存失效）。
        self.runJavaScript(
            f"try{{window.__sdThemeMode={_esc_js(mode)};"
            f"window.__sdEntryTarget={_esc_js(entry_target)};}}catch(e){{}}"
            f"if(window.__sdApplyEntryTheme)window.__sdApplyEntryTheme(true);")

    def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
        # 主题诊断：保留 console.log 上报通道（前缀 SDTHEME），
        # 诊断优先于下面的级别过滤。
        if isinstance(message, str) and message.startswith("SDTHEME "):
            _theme_debug_log(message[len("SDTHEME "):])
            return
        # 仅打印 Error 级别，屏蔽词库自身的 console.log / console.info 调试噪音。
        # 旧默认实现会把所有 JS 控制台消息（含普通调试）打到 stderr，前缀 "js:"。
        if level != QWebEnginePage.JavaScriptConsoleMessageLevel.ErrorMessageLevel:
            return
        src = f" ({sourceID}:{lineNumber})" if sourceID else ""
        print(f"[JS错误]{src} {message}", file=sys.stderr)

    def acceptNavigationRequest(self, url, nav_type, is_main):
        scheme = url.scheme()
        if scheme == "entry":
            target = url.toString()[len("entry://"):]
            self.entryLink.emit(unquote(target))
            return False
        if scheme == "sound":
            return False
        if scheme == "mdx":
            # mdx:// 协议的导航处理：
            # 1) 资源路径（带文件扩展名）→ 阻止导航，避免空白页；
            # 2) 词条路径（无扩展名）→ 转为词条查询，如 OALDPEX 的
            #    Configuration 按钮点击后浏览器解析为 mdx://{id}/oaldpexconfig，
            #    应触发 do_lookup("oaldpexconfig") 而非替换页面。
            raw_path = url.path().strip("/")
            if not raw_path:
                return False
            # 去掉 query / fragment（浏览器可能附加参数）
            raw_path = raw_path.split("?")[0].split("#")[0]
            decoded = unquote(raw_path)
            # 检查是否为资源文件（带扩展名）
            low = decoded.lower()
            dot = low.rfind(".")
            ext = low[dot:] if dot >= 0 else ""
            if ext in _MDX_RESOURCE_EXTS:
                return False
            self.entryLink.emit(decoded)
            return False
        return super().acceptNavigationRequest(url, nav_type, is_main)


class EntryView(QWebEngineView):
    """词条视图：接管右键菜单。

    原生菜单只有「复制 / 全选 / 后退」等通用项，这里额外加一条
    「搜索「xxx」」——在释义里选中任意词后右键即可直接查它，
    免去手动复制到搜索框的步骤。

    注意：重写 contextMenuEvent 且不调用基类实现，因此默认菜单不会出现，
    下面把常用项（复制 / 后退 / 重新加载 / 全选）一并保留，功能不减。
    """

    search_requested = Signal(str)

    # 菜单标签的最大显示长度，过长会截断，避免撑爆菜单宽度
    LABEL_MAX = 24

    def contextMenuEvent(self, event):
        page = self.page()
        if page is None:
            return

        # 归一化空白：释义里跨行选中会带换行符，压成单个空格才能正常查词
        sel = " ".join((page.selectedText() or "").split())

        menu = QMenu(self)
        act_search = None
        if sel:
            label = (sel if len(sel) <= self.LABEL_MAX
                     else sel[:self.LABEL_MAX] + "…")
            act_search = menu.addAction(_("搜索「{}」").format(label))
            menu.addAction(_("复制"), lambda: self._copy(sel))
            menu.addSeparator()

        act_back = menu.addAction(_("后退"))
        # setHtml 也会进历史，故以 action 的可用状态为准
        act_back.setEnabled(page.action(QWebEnginePage.WebAction.Back).isEnabled())
        act_reload = menu.addAction(_("重新加载"))
        menu.addSeparator()
        act_all = menu.addAction(_("全选"))

        chosen = menu.exec(event.globalPos())
        if chosen is None:
            return
        if chosen is act_search:
            self.search_requested.emit(sel)
        elif chosen is act_back:
            page.triggerAction(QWebEnginePage.WebAction.Back)
        elif chosen is act_reload:
            page.triggerAction(QWebEnginePage.WebAction.Reload)
        elif chosen is act_all:
            page.triggerAction(QWebEnginePage.WebAction.SelectAll)

    @staticmethod
    def _copy(text: str):
        clipboard = QGuiApplication.clipboard()
        clipboard.setText(text, QClipboard.Mode.Clipboard)


# ----------------------------------------------------------------------
# 主窗口
# ----------------------------------------------------------------------


class _StayOpenMenu(QMenu):
    """下拉菜单：点击「可勾选」项时不自动关闭，便于一次性勾选多个分组；
    非勾选项（如「新建分组…」）仍按默认行为触发并关闭。"""

    def mouseReleaseEvent(self, event):
        action = self.actionAt(event.pos())
        if action is not None and action.isCheckable():
            action.trigger()   # 自行切换勾选状态并发出 triggered
            return             # 拦截默认行为，阻止菜单关闭
        super().mouseReleaseEvent(event)


class _HeadwordLabel(QLabel):
    """固定词条标题：宽度跟着词形走，窄窗口里过长时右端省略。

    水平策略用 Preferred + 自定义 sizeHint，让 ★ / 「显示笔记」能紧贴词形
    右侧排列，而不是被词形的 stretch 顶到标题条最右端。MAX_WIDTH 给长词
    一个上限，避免按钮被挤到窗口外；minimumSizeHint 宽度给 0，窗口变窄时
    优先压缩词形（省略显示），按钮始终完整可见。完整词仍可由 tooltip 看到。
    """

    MAX_WIDTH = 320

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setSizePolicy(QSizePolicy.Policy.Preferred,
                           QSizePolicy.Policy.Preferred)
        self.setWordWrap(False)
        self.setMinimumWidth(0)

    def sizeHint(self):
        # QSS 里词形左右各有 2px padding，sizeHint 一并算进去，
        # 否则短词会被 elidedText() 误省略掉最后一个字母。
        text_w = QFontMetrics(self.font()).horizontalAdvance(self.text())
        return QSize(min(text_w, self.MAX_WIDTH) + 4,
                     super().sizeHint().height())

    def minimumSizeHint(self):
        return QSize(0, super().minimumSizeHint().height())

    def paintEvent(self, event):
        rect = self.contentsRect()
        elided = QFontMetrics(self.font()).elidedText(
            self.text(), Qt.TextElideMode.ElideRight, rect.width())
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(
            rect, self.alignment() | Qt.AlignmentFlag.AlignVCenter, elided)


class MainWindow(QMainWindow):
    settings_saved = Signal()      # 设置已保存（app 层据此重绑快捷键）
    wordbook_changed = Signal()    # 生词本内容变化
    dicts_changed = Signal()       # 词库增删/顺序变化（由管理对话框发出）
    quit_requested = Signal()      # 要求彻底退出进程（未启用"最小化到托盘"时点关闭）

    def __init__(self, service: DictionaryService, config: Config,
                 wordbook: WordBook, theme_manager: "_theme.ThemeManager | None" = None,
                 history: "HistoryBook | None" = None,
                 notes: "Notes | None" = None, parent=None):
        super().__init__(parent)
        self._service = service
        self._config = config
        self.wordbook = wordbook
        # 查询历史（可选：测试里不传即不记录）
        self.history = history
        # 笔记门面：正式启动由 app 层注入共享的 Database；测试里不传时用一个
        # 内存库，保证所有笔记相关方法都有真实实现，不需要到处判 None。
        self.notes = notes if notes is not None else Notes(
            Database(":memory:"), "local")
        # 笔记编辑器的状态：_note_word 是「当前编辑器内容属于哪个词」，
        # 与 _current_word 分开，防止切词瞬间把上一条内容写到新词上。
        self._note_word = ""
        self._note_dirty = False
        self._note_loading = False
        self._note_timer = QTimer(self, singleShot=True, interval=700)
        self._note_timer.timeout.connect(self._flush_note)
        self._theme_manager = theme_manager
        self._results: list[EntryResult] = []
        self._current_word = ""
        # 上一次查词时"已挂载完成、实际参与查询"的词库 id 集合。
        # 词库是后台异步挂载的：若查词时某部词库尚未挂载完，它不会出现在结果里；
        # 该词库挂载完成后需要据此判断"本次结果不完整"并自动重查补齐。
        self._queried_dict_ids: set[int] = set()
        self._history: list[str] = []
        self._hist_pos = -1
        self._tray = None               # 由 app 层注入
        self._tray_message_shown = False
        self._wordbook_dialog = None
        self._dict_dialog = None
        self._history_dialog = None

        self.setWindowTitle(f"TinyDict v{__version__}")
        self.resize(980, 680)
        self._apply_qss()

        self._build_ui()
        # 恢复上次退出时的窗口大小 / 位置 / 左右栏比例
        # （必须在 _build_ui 之后，那时 splitter 才存在）
        self._restore_window_state()
        QGuiApplication.instance().aboutToQuit.connect(self._save_window_state)
        # 词条标题条 ★（收藏）初始状态 + 生词变化时同步刷新
        self._reload_groups()
        self.wordbook_changed.connect(self._reload_groups)
        self._view.setHtml(welcome_page(self._current_theme_mode()), QUrl("mdx://0/"))
        self._suggest_timer = QTimer(self, singleShot=True, interval=250)
        self._suggest_timer.timeout.connect(self._refresh_suggestions)
        # 程序化填入搜索框（划词查词 / 方向键选词）时抑制联想刷新，
        # 但不能 blockSignals：Qt 靠 textChanged 刷新 QLineEdit 自带的
        # 清除按钮，阻塞后按钮不会亮起（划词后清除按钮不出现的根因）。
        self._suppress_suggest = False
        # 启动时搜索框是空的，先把最近查过的词列出来（有历史才显示）
        self._refresh_suggestions()

        # 词库后台挂载进度 / 完成（挂载式架构：后台加载 key 索引）。
        # 只能 connect 一次：Qt 对相同的 (signal, slot) 不做去重，重复连接
        # 会让槽函数每次被调用多遍（此前这里有两段几乎一样的连接代码，
        # 导致每部词库挂载完成后 _on_dict_mounted 触发两次）。
        self._service.mount_progress.connect(self._on_mount_progress)
        self._service.dict_mounted.connect(self._on_dict_mounted)
        self._service.dict_mount_failed.connect(
            lambda _id, _msg: self._refresh_dict_status())
        self._service.mount_finished.connect(self._refresh_dict_status)

        # 主题变化时自动刷新
        if self._theme_manager is not None:
            self._theme_manager.theme_changed.connect(self._reapply_theme)

    # ------------------------------------------------------------ 主题切换
    def _current_theme_mode(self) -> str:
        """返回当前生效的主题模式（"light" 或 "dark"）。"""
        if self._theme_manager is not None:
            return self._theme_manager.mode
        return _theme.resolve_theme(str(self._config["theme"]))

    def _apply_qss(self):
        """根据当前主题设置主窗口的 QSS。"""
        self.setStyleSheet(_theme.app_qss(self._current_theme_mode()))

    def _entry_target(self) -> str:
        """返回词条页的目标明暗（"light" / "dark" / "native"）。

        由「词条页配色」设置 + 当前应用主题共同决定；解析规则在
        theme.resolve_entry_theme() 里，对任何词库通用。
        """
        return _theme.resolve_entry_theme(
            str(self._config["entry_theme"]), self._current_theme_mode())

    def _apply_page_background(self):
        """设置词条页画布颜色，兜住"无背景色词条/加载瞬间"的显示。

        Qt WebEngine 的 prefers-color-scheme 只认操作系统：系统深色时
        UA 画布默认是黑色，即便应用已切到浅色主题。这里显式指定画布颜色
        来纠正。画布色同时也是通用反色滤镜的底板——滤镜只作用于 DOM 内部，
        透明区域透出的正是这个画布色，因此它天然等于目标明暗。
        """
        if self._page is None:
            return
        self._page.setBackgroundColor(
            QColor(255, 255, 255) if self._current_theme_mode() == "light"
            else QColor(30, 30, 30))

    def _schedule_theme_probe(self):
        """诊断模式：渲染后在几个关键时间点取词条页明暗状态写入日志。

        时间点覆盖「词库脚本/CSS 异步生效」的常见窗口（含 1200ms 揭幕
        之后），足够看清结论是在哪个时刻、被什么改变的。
        """
        if self._page is None:
            return
        for ms in (400, 1000, 2200, 5000):
            QTimer.singleShot(ms, lambda: self._page.runJavaScript(
                _THEME_PROBE_JS,
                lambda v: _theme_debug_log(str(v))))

    def _reapply_theme(self, new_mode: str):
        """主题变化时调用：更新 QSS、通知 DictPage、并重新渲染当前词条。"""
        self._apply_qss()
        self._refresh_nav_icons()
        self._apply_page_background()
        # 让已加载词条立即按新的目标明暗重算（无需重新渲染也能生效）
        self._page.set_theme_mode(new_mode, self._entry_target())
        if self._results:
            self._render_current()
        elif self._current_word:
            # 有当前查词词但结果被清空（少见），重新查一次即可
            self.do_lookup(self._current_word, push_history=False)
        else:
            # 欢迎页也换肤
            self._view.setHtml(
                welcome_page(new_mode), QUrl("mdx://0/"))

    def _refresh_nav_icons(self):
        """给顶栏导航按钮 / 「更多」下拉重画图标，描边色取当前主题的文字色。

        导航图标是用 QPainter 现画的位图，不像 QSS 里的 color 会随主题自动变，
        所以换肤时必须重画一次，否则浅色主题下会残留深灰图标、几乎看不见。
        调用方：首次建窗口在 _build_ui 末尾，之后每次换肤在 _reapply_theme。
        """
        if not getattr(self, "_nav_buttons", None):
            return  # _build_ui 之前被调用时直接跳过（理论上不会发生）
        color = QColor(_theme.toolbutton_fg(self._current_theme_mode()))
        icon_size = QSize(15, 15)
        for btn, kind in self._nav_buttons:
            btn.setIcon(nav_icon(kind, color))
            btn.setIconSize(icon_size)
        # 「更多」下拉按钮本身 + 菜单里的三项动作都要重画（同样不随主题自动变）
        if getattr(self, "_more_btn", None) is not None:
            self._more_btn.setIcon(nav_icon("menu", color))
            self._more_btn.setIconSize(icon_size)
        if getattr(self, "_more_menu", None) is not None:
            for act, kind in (
                (self._act_pin, "pin"),
                (self._act_settings, "settings"),
                (self._act_about, "about"),
            ):
                act.setIcon(nav_icon(kind, color))
        # 收藏星和笔记圆点也是位图，换肤时一并重画，否则会残留上一套
        # 主题的颜色。首次建窗口时标题条还没建好（本函数在 _build_ui
        # 中段调用），由标题条创建处补画。
        if getattr(self, "_btn_star", None) is not None:
            self._apply_star_icon()
        if getattr(self, "_chk_notes", None) is not None:
            self._refresh_note_indicator()
        # 胶囊文字是 QSS 画的，不跟主题自动换色，换肤时重建
        self._refresh_library_badges()

    def _apply_star_icon(self):
        """按当前主题 + 收藏状态重画标题条的收藏星。

        已收藏保持金色强调，未收藏改成中性黑白灰（浅色近黑、深色近白），
        两者都随主题取值、都不写死白色。图标是 QPainter 位图，QSS 的
        color 对它无效，所以收藏变化和换肤都必须重新生成；空心态内部
        保持透明，透出的是标题条背景。
        """
        mode = self._current_theme_mode()
        filled = bool(getattr(self, "_star_filled", False))
        color = QColor(_theme.star_color(mode) if filled
                       else _theme.star_neutral_color(mode))
        self._btn_star.setIcon(star_icon(filled, color))
        self._btn_star.setIconSize(QSize(20, 20))

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 6)
        root.setSpacing(6)

        # ---- 顶栏
        # 左侧只保留浏览导航（← →），右侧是功能工具栏（词库 / 生词本 /
        # 历史 / 更多）。原来放在这里的 ★ 收藏按钮移到词条标题条里，
        # 这样收藏、笔记开关都紧挨当前单词。
        top = QHBoxLayout()
        top.setSpacing(4)

        self._btn_back = QToolButton(text="←", enabled=False)
        self._btn_back.setToolTip(_("后退"))
        self._btn_back.clicked.connect(self._go_back)
        self._btn_fwd = QToolButton(text="→", enabled=False)
        self._btn_fwd.setToolTip(_("前进"))
        self._btn_fwd.clicked.connect(self._go_forward)
        top.addWidget(self._btn_back)
        top.addWidget(self._btn_fwd)

        # 导航（后退 / 前进）与功能按钮之间用一条竖分隔线，把「浏览导航」和
        # 「功能工具栏」两组在视觉上分开。用 QFrame 竖线而非「|」文字：它会随
        # 主题换色、与按钮垂直居中对齐，比字符更整齐。objectName 对应主题里的
        # QFrame#nav_sep 样式（浅/深两套）。
        self._nav_sep = QFrame(objectName="nav_sep")
        self._nav_sep.setFrameShape(QFrame.Shape.VLine)
        self._nav_sep.setLineWidth(0)
        self._nav_sep.setMidLineWidth(0)
        top.addWidget(self._nav_sep)

        # 搜索框移到左侧候选词列表上方（见下方 left_panel），顶栏不再单独
        # 占一行那么宽的位置；完整提示挪到 tooltip，窄框里只留短占位文。
        self.search_edit = QLineEdit(objectName="search_edit")
        self.search_edit.setPlaceholderText(_("输入单词，回车查词"))
        self.search_edit.setToolTip(
            _("输入单词查询，回车查词（Ctrl+Alt+D 显示/隐藏窗口）"))
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.returnPressed.connect(self._on_return)
        self.search_edit.textChanged.connect(self._on_text_changed)
        # 方向键在候选列表里上下移动选择（否则只能拿鼠标点）
        self.search_edit.installEventFilter(self)

        # 弹性空白：把后续的功能工具栏（词库 / 生词本 / 历史 / 更多）顶到窗口右侧，
        # 与左侧的「← →」分组拉开距离。
        top.addStretch(1)

        # 词典功能按钮（词库 / 生词本 / 历史）—— 与查词直接相关，各自成独立按钮；
        # 窗口 / 应用级功能（置顶窗口 / 设置 / 关于）收进「更多」下拉，和词典按钮
        # 分开。图标是运行时用 QPainter 画的（见 icons.nav_icon），浅/深主题下颜色
        # 不同，统一在 _refresh_nav_icons 里重画，因此这里只建按钮、挂信号。
        self._nav_buttons = []
        for kind, text, tip, slot in (
            ("dict", _("词库"), _("管理 MDX 词库（导入 / 删除 / 优先级）"),
             self.open_dict_manager),
            ("wordbook", _("单词本"), _("查看单词本"), self.open_wordbook),
            ("history", _("历史"), _("查看查询历史"), self.open_history),
        ):
            btn = QToolButton(text=text)
            btn.setToolTip(tip)
            # 图标与文字并排：保留文字标签，避免只剩图形时看不懂
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            btn.clicked.connect(slot)
            top.addWidget(btn)
            self._nav_buttons.append((btn, kind))

        # 「更多」下拉：置顶窗口 / 设置 / 关于。
        # 笔记面板开关已移到词条标题条右侧的工具胶囊，这里不再重复放一项。
        # 置顶窗口 是可勾选的动作（对应原先的 checkable 按钮），勾选即常驻最前；
        # 设置 / 关于 打开对应对话框。InstantPopup：点击按钮立刻弹出菜单。
        more = QToolButton(text=_("更多"))
        more.setToolTip(_("置顶窗口、设置、关于"))
        more.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        more_menu = QMenu(more)
        more.setMenu(more_menu)

        act_pin = more_menu.addAction(_("置顶窗口"))
        act_pin.setCheckable(True)
        act_pin.setToolTip(_("窗口常驻最前"))
        act_pin.triggered.connect(self._on_pin)
        more_menu.addSeparator()
        act_settings = more_menu.addAction(_("设置"))
        act_settings.setToolTip(_("快捷键等设置"))
        act_settings.triggered.connect(self.open_settings)
        act_about = more_menu.addAction(_("关于"))
        act_about.setToolTip(_("关于本软件"))
        act_about.triggered.connect(self.open_about)

        top.addWidget(more)
        # 供 _refresh_nav_icons 重画图标，以及将来需要改下拉内容时定位
        self._more_btn = more
        self._more_menu = more_menu
        self._act_pin = act_pin
        self._act_settings = act_settings
        self._act_about = act_about
        self._refresh_nav_icons()
        root.addLayout(top)

        # ---- 词典切换（多部词库命中时显示在词条页上方）
        self._tabs = QTabBar()
        self._tabs.setExpanding(False)
        self._tabs.setUsesScrollButtons(True)
        self._tabs.currentChanged.connect(self._render_current)
        self._tabs.hide()

        # ---- 左建议列表 + 右词条渲染
        self.suggest_list = QListWidget(objectName="suggest_list")
        self.suggest_list.itemClicked.connect(self._on_suggestion_clicked)

        self._handler = MdxSchemeHandler(self._service)
        self._profile = QWebEngineProfile(self)  # 离线 profile（无磁盘缓存）
        self._profile.installUrlSchemeHandler(b"mdx", self._handler)
        # 必须保留拦截器实例引用：否则 Python 对象被 GC 后，C++ 侧回调丢失，
        # 外网请求会悄悄放行（表现为仍能看到 SSL handshake 错误）。
        self._offline_blocker = OfflineBlocker(self._config)
        try:
            self._profile.setUrlRequestInterceptor(self._offline_blocker)
        except AttributeError:
            pass  # 新版本 Qt 移除该 API 时跳过（mdx 本身也无远程内容）
        self._page = DictPage(self._profile, self,
                              theme_mode=self._current_theme_mode())
        self._apply_page_background()
        self._page.entryLink.connect(self.do_lookup)
        # 词条内的 entry:// / mdx:// 链接经前端改写为 location.hash 片段通信，
        # 在此监听 urlChanged 解析片段后发起查词（绕开自定义 scheme 导航变空白）。
        self._page.urlChanged.connect(self._on_url_fragment)
        settings = self._page.settings()
        settings.setFontFamily(
            QWebEngineSettings.FontFamily.StandardFont, "Microsoft YaHei")
        settings.setFontFamily(
            QWebEngineSettings.FontFamily.SansSerifFont, "Microsoft YaHei")
        settings.setAttribute(
            QWebEngineSettings.WebAttribute.LocalContentCanAccessFileUrls, True)

        self._view = EntryView()
        self._view.setPage(self._page)
        # QWebEngineView 的垂直策略默认只是 Preferred，和标题条 / 词典标签
        # 一样带 GrowFlag：QVBoxLayout 会把多余高度按比例分给三者。实测
        # 收起笔记面板后 entry_page 从 420 涨到 554，标题条被撑高 41→45。
        # 让词条内容独占剩余空间，标题条与标签只按自己的 sizeHint 排。
        self._view.setSizePolicy(QSizePolicy.Policy.Expanding,
                                 QSizePolicy.Policy.Expanding)
        # 右键「搜索「xxx」」：以选中的文本直接查词
        self._view.search_requested.connect(self.do_lookup)

        # 固定词条标题条：两行都在同一条底部分隔线之上。
        # 第一行：词形 + 圆角「工具胶囊」（★ 收藏 | 分隔线 | ● + 显示笔记）；
        # 第二行：词汇库胶囊（全局单词本归属，不是词典正文）。
        # 词典内容从分隔线下方才开始，避免把全局信息混进词条释义。
        self._entry_header = QFrame(objectName="entry_header")
        # 硬约束厚度：收录 / 未收录 / 有无词典标签 / 有无胶囊 / 笔记开合 /
        # 窗口缩放都不该让标题条"跳一下"。
        self._entry_header.setFixedHeight(_ENTRY_HEADER_HEIGHT)
        header_vbox = QVBoxLayout(self._entry_header)
        # 底部留 1px 给 header 的 border-bottom：胶囊行若贴到边缘会把这条
        # 分隔线盖掉，词典内容看起来就和全局信息连成一片了。
        header_vbox.setContentsMargins(0, 0, 0, 1)
        header_vbox.setSpacing(0)

        self._entry_header_row = QWidget(objectName="entry_header_row")
        outer = QHBoxLayout(self._entry_header_row)
        outer.setContentsMargins(12, 0, 12, 0)
        outer.setSpacing(14)
        header_vbox.addWidget(self._entry_header_row, stretch=1)

        # 词形：宽度按词形自适应，过长时右端省略；末尾 spacer 吃掉剩余
        # 宽度，让工具胶囊紧跟词形右侧，而不是被顶到标题条最右端。
        self._entry_title_layout = QHBoxLayout()
        self._entry_title_layout.setContentsMargins(0, 0, 0, 0)
        self._entry_title_layout.setSpacing(0)
        self._entry_headword = _HeadwordLabel(objectName="entry_headword")
        self._entry_headword.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._entry_title_layout.addWidget(self._entry_headword)
        outer.addLayout(self._entry_title_layout)

        # 工具胶囊：淡灰圆角底 + 细描边，把收藏 / 笔记开关收成一组。
        # 高度跟词条内容对齐用 AlignVCenter，胶囊自身由内容撑出厚度。
        self._entry_tools_host = QFrame(objectName="entry_tools")
        tools = QHBoxLayout(self._entry_tools_host)
        tools.setContentsMargins(4, 3, 8, 3)
        tools.setSpacing(6)
        self._entry_tools_layout = tools

        # 收藏星沿用原来的可勾选分组菜单；只是从顶栏搬进词条标题条。
        # 图标用 QPainter 矢量绘制（见 icons.star_icon），不再用 ☆ / ★ 字符：
        # 空心字形在 18px 下会栅格化成锯齿毛边，而实心字形不会，视觉不一致。
        self._btn_star = QToolButton(objectName="entry_star_btn")
        self._btn_star.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._btn_star.setToolTip(_("点 ★ 选择加入 / 移出哪些生词本"))
        self._btn_star.setVisible(False)   # 启动无当前词，先藏起来
        self._star_filled = False         # 未收藏；切换时只重画图标，不改文字
        self._star_menu = _StayOpenMenu(self._btn_star)
        self._btn_star.setMenu(self._star_menu)
        self._btn_star.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._star_menu.aboutToShow.connect(self._build_star_menu)
        tools.addWidget(self._btn_star)
        # _refresh_nav_icons() 在建标题条之前就跑过了，这里补一次首次绘制。
        self._apply_star_icon()

        # 细分隔线：收藏与笔记是两组功能，用一条竖线轻轻分开。
        self._entry_tool_sep = QFrame(objectName="entry_tool_sep")
        self._entry_tool_sep.setFixedWidth(1)
        tools.addWidget(self._entry_tool_sep)

        # 笔记面板开关：「圆点 + 勾选框」组成一个紧贴的小控件组，圆点在
        # 勾选框左边（不是夹在方框与文字之间）。勾选 = 面板展开，状态写回
        # notes_visible；圆点只做「有笔记」标识，勾选仍由用户手动控制。
        # 圆点用固定尺寸的 QLabel + 透明占位图，切词时整组宽度不左右跳。
        self._notes_group = QWidget(objectName="entry_notes_group")
        group = QHBoxLayout(self._notes_group)
        group.setContentsMargins(0, 0, 0, 0)
        group.setSpacing(4)
        self._note_dot = QLabel(objectName="entry_note_dot")
        self._note_dot.setFixedSize(10, 10)
        self._note_dot.setScaledContents(False)
        group.addWidget(self._note_dot)
        self._chk_notes = QCheckBox(
            _("显示笔记"), objectName="entry_notes_cb")
        self._chk_notes.setChecked(bool(self._config["notes_visible"]))
        self._chk_notes.toggled.connect(self._toggle_notes_panel)
        group.addWidget(self._chk_notes)
        tools.addWidget(self._notes_group)

        outer.addWidget(self._entry_tools_host,
                        alignment=Qt.AlignmentFlag.AlignVCenter)
        outer.addStretch(1)
        self._entry_header.setVisible(False)
        # 首次绘制：无当前词 → 圆点隐藏 + 默认 tooltip
        self._refresh_note_indicator()

        # 词汇库胶囊行放进食条标题内部，作为第二行；它不是词典正文的一部分。
        # 胶囊一库一颗、取该库自己的颜色；不在行首另加「词汇库」提示，
        # 语义由胶囊自身 tooltip 给出。没收录时整行隐藏（首页仍是两行高度
        # 但不渲染），切词 / 换肤 / 收藏变化重画。
        self._library_badge_bar = QFrame(objectName="entry_lib_badges")
        badge_layout = QHBoxLayout(self._library_badge_bar)
        badge_layout.setContentsMargins(12, 2, 12, 5)
        badge_layout.setSpacing(6)
        badge_layout.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._library_badge_layout = badge_layout
        self._library_badge_bar.setVisible(False)
        header_vbox.addWidget(self._library_badge_bar)

        # 词条页容器：顶部词典切换标签 + 固定标题条 + 下方词条内容。
        # 切换标签和标题条都只压在词条内容上方，不再横跨左侧联想列表。
        entry_page = QWidget()
        entry_vbox = QVBoxLayout(entry_page)
        entry_vbox.setContentsMargins(0, 0, 0, 0)
        entry_vbox.setSpacing(0)
        entry_vbox.addWidget(self._tabs)
        entry_vbox.addWidget(self._entry_header)
        entry_vbox.addWidget(self._view)

        # 左侧面板：搜索框与候选词列表同属一个带边框的卡片（#search_panel），
        # 输入框在上、结果紧贴其下，视觉上是一个整体；搜索框不再单独横跨
        # 整个窗口顶栏。间距设 0，让两者无缝接成一体。
        left_panel = QFrame(objectName="search_panel")
        left_vbox = QVBoxLayout(left_panel)
        left_vbox.setContentsMargins(0, 0, 0, 0)
        left_vbox.setSpacing(0)
        left_vbox.addWidget(self.search_edit)
        left_vbox.addWidget(self.suggest_list, stretch=1)

        # 笔记面板挂在词条页下方：垂直 splitter 让用户可以把它拉高/收窄。
        # 水平 splitter 仍然只管「左侧候选 / 右侧内容」的比例，配置里保存的
        # splitter_state 因此和旧版本完全兼容。
        self._notes_panel = self._build_notes_panel()
        # 启动页是欢迎页、还没有当前词条，笔记面板不能先挂出来。
        # 进入词条后由 _update_entry_header() 按用户上次的选择自动恢复。
        self._apply_notes_visibility()
        self._notes_splitter = QSplitter(Qt.Orientation.Vertical)
        self._notes_splitter.addWidget(entry_page)
        self._notes_splitter.addWidget(self._notes_panel)
        self._notes_splitter.setStretchFactor(0, 1)
        self._notes_splitter.setStretchFactor(1, 0)
        self._notes_splitter.setSizes([540, 130])

        # 存为成员：退出时要 saveState() 持久化左右栏比例
        self._splitter = QSplitter(Qt.Orientation.Horizontal)
        self._splitter.addWidget(left_panel)
        self._splitter.addWidget(self._notes_splitter)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setSizes([230, 750])
        root.addWidget(self._splitter, stretch=1)

        self.setCentralWidget(central)

        # ---- 状态栏
        status = QStatusBar()
        self._status_dict = QLabel("未加载词库")
        self._status_dict.setTextFormat(Qt.TextFormat.RichText)
        self._status_dict.setOpenExternalLinks(False)
        self._status_dict.linkActivated.connect(self.open_dict_manager)
        self._status_info = QLabel("")
        status.addWidget(self._status_dict)
        status.addPermanentWidget(self._status_info)
        self.setStatusBar(status)
        self._refresh_dict_status()

    # ------------------------------------------------------------ 搜索建议
    def _on_text_changed(self, text: str):
        # 抑制期只跳过联想刷新；textChanged 照常发射，QLineEdit 内部的
        # 清除按钮得以按内容显隐。
        if self._suppress_suggest:
            return
        self._suggest_timer.start()

    def _set_search_text(self, word: str):
        """程序化填入搜索框：不触发联想刷新，但保留 textChanged 信号。"""
        if self.search_edit.text() == word:
            return
        self._suppress_suggest = True
        try:
            self.search_edit.setText(word)
        finally:
            self._suppress_suggest = False

    def _refresh_suggestions(self):
        text = self.search_edit.text().strip()
        self.suggest_list.clear()
        if not text:
            # 还没输入时，把最近查过的词直接列出来，点一下就能再看
            self._fill_recent_history()
            return
        suggestions = self._service.suggest(text, limit=30)
        # 词库没收录的词也要能成为一条「当前词条」：否则候选列表里没有它，
        # 用户点不到、★ 收藏和后续笔记也就没有依附对象。所以只要联想结果里
        # 没有同名词条，就把输入词本身作为首条插入（斜体 + tooltip 标明）。
        # 已有同名词条（忽略大小写）时不重复插入，保持词库原本的优先级顺序。
        if not any(w.casefold() == text.casefold() for w in suggestions):
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, text)
            item.setData(_VIRTUAL_ENTRY_ROLE, True)
            item.setToolTip(
                _("「{}」在词库里没有对应词条，仍可作为当前词条收藏到生词本。")
                .format(text))
            font = item.font()
            font.setItalic(True)
            item.setFont(font)
            self.suggest_list.addItem(item)
        for word in suggestions:
            item = QListWidgetItem(word)
            item.setToolTip(word)
            self.suggest_list.addItem(item)

    def _fill_recent_history(self):
        """搜索框为空时用最近的查询历史填充候选列表。"""
        if self.history is None:
            return
        if not bool(self._config["history_enabled"]):
            return
        for word, queried_at, times in self.history.recent(limit=30):
            item = QListWidgetItem(display_text(word, queried_at, times))
            item.setData(Qt.ItemDataRole.UserRole, word)
            item.setToolTip(_("{} · 最近查过").format(word))
            self.suggest_list.addItem(item)

    def _on_suggestion_clicked(self, item: QListWidgetItem):
        # 是否把点击的词条同步写入搜索框，由设置 fill_input_on_select 控制
        # （默认关闭：只显示释义，不改变搜索框内容，便于在候选列表里连续浏览）。
        # 历史记录项的显示文本带时间后缀，真正的词存在 UserRole 里
        word = item.data(Qt.ItemDataRole.UserRole) or item.text()
        self.do_lookup(
            str(word),
            sync_input=bool(self._config["fill_input_on_select"]),
        )

    def eventFilter(self, obj, event):
        """搜索框的上下键在候选列表里移动选择（默认只能用鼠标点）。

        PageUp / PageDown 一次跳 5 条，长列表翻得快些。事件在这里被吃掉
        （返回 True），避免 QLineEdit 再拿它做光标移动。
        """
        if obj is not self.search_edit or event.type() != QEvent.Type.KeyPress:
            return super().eventFilter(obj, event)
        steps = {
            Qt.Key.Key_Up: -1,
            Qt.Key.Key_Down: 1,
            Qt.Key.Key_PageUp: -5,
            Qt.Key.Key_PageDown: 5,
        }.get(event.key())
        if steps is None or self.suggest_list.count() == 0:
            return super().eventFilter(obj, event)
        self._move_suggestion(steps)
        return True

    def _move_suggestion(self, steps: int):
        """把候选列表的高亮移动 steps 行（到头后停在原地，不循环）。"""
        count = self.suggest_list.count()
        row = self.suggest_list.currentRow()
        if row < 0:
            row = 0 if steps > 0 else count - 1
        else:
            row = min(max(row + steps, 0), count - 1)
        self.suggest_list.setCurrentRow(row)
        item = self.suggest_list.item(row)
        if item is None:
            return
        self.suggest_list.scrollToItem(item)
        # 与鼠标点击行为保持一致：仅在配置要求时才同步填入搜索框。
        # 用 _set_search_text 抑制联想刷新（否则会把刚移动过去的高亮冲掉），
        # 同时保留 textChanged 让清除按钮正常显隐。
        if self._config["fill_input_on_select"]:
            # 与点击候选一致取 UserRole：历史条目的显示文本带时间后缀，
            # 直接把 item.text() 填进搜索框会把时间戳也带进去。
            word = str(item.data(Qt.ItemDataRole.UserRole) or item.text())
            self._set_search_text(word)

    def _on_return(self):
        # 上下键选中的候选词优先于输入框原文：未开启「填入搜索框」时，
        # 两者并不相同，直接回车必须以看到的高亮项为准。
        item = self.suggest_list.currentItem()
        # 与鼠标点击一致：优先取 UserRole 里的真词。历史条目的显示文本是
        # 「word    （时间）」，直接用 text() 会把时间也当成词去查。
        text = ""
        if item is not None:
            text = str(item.data(Qt.ItemDataRole.UserRole) or item.text()).strip()
        if not text:
            text = self.search_edit.text().strip()
        if text:
            self.do_lookup(text)

    # ---------------------------------------------------------------- 查词
    # ---------------------------------------------------- entry:// 链接通信通道
    def _on_url_fragment(self, url: QUrl):
        """监听 urlChanged：词组内的 entry:// / mdx:// 链接经前端改写为
        location.hash 片段以避免主帧导航变空白，这里解析后处理。

        - #sdentry:<word>  ：词条互链 / 候选导航，解析后查词；
        - #sdconfig:<id>:<json> ：localStorage 桥回写，把该词典的配置快照
          整体持久化到 data_dir()/dict_config/<id>.json。
        """
        frag = url.fragment()
        if not frag:
            return
        if frag.startswith("sdentry:"):
            word = unquote(frag[len("sdentry:"):])
            # 清除 hash（仅修正 URL，不触发导航），避免历史污染与重复触发
            self._page.runJavaScript(
                "try{history.replaceState(null,'',location.pathname+"
                "location.search);}catch(e){}"
            )
            self.do_lookup(word)
            return
        if frag.startswith("sdconfig:"):
            rest = frag[len("sdconfig:"):]
            dict_part, _, json_str = rest.partition(":")
            try:
                did = int(dict_part)
                data = json.loads(unquote(json_str))
                if isinstance(data, dict):
                    dict_config.replace_dict_config(did, data)
            except (ValueError, json.JSONDecodeError, OSError):
                pass
            self._page.runJavaScript(
                "try{history.replaceState(null,'',location.pathname+"
                "location.search);}catch(e){}"
            )
            return

    # ------------------------------------------------------------ 词条笔记
    def _build_notes_panel(self):
        """词条页下方的笔记面板：标题 + 保存状态 + 冲突提示 + 编辑区。"""
        panel = QFrame(objectName="notes_panel")
        vbox = QVBoxLayout(panel)
        vbox.setContentsMargins(8, 4, 8, 6)
        vbox.setSpacing(4)

        head = QHBoxLayout()
        head.setSpacing(6)
        self._notes_title = QLabel(_("笔记"), objectName="notes_title")
        head.addWidget(self._notes_title)
        self._notes_state = QLabel("", objectName="notes_state")
        head.addWidget(self._notes_state)
        head.addStretch(1)
        self._btn_note_conflicts = QToolButton(objectName="notes_conflict_btn")
        self._btn_note_conflicts.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._btn_note_conflicts.setToolTip(_("查看两端冲突的笔记并人工合并"))
        self._btn_note_conflicts.clicked.connect(self._open_note_conflicts)
        head.addWidget(self._btn_note_conflicts)
        self._btn_note_transfer = QToolButton(text=_("导入 / 导出"))
        self._btn_note_transfer.setToolButtonStyle(
            Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._btn_note_transfer.setToolTip(
            _("导出笔记备份，或从另一台设备导入并合并"))
        self._btn_note_transfer.clicked.connect(self._open_notes_transfer)
        head.addWidget(self._btn_note_transfer)
        vbox.addLayout(head)

        self._notes_editor = QTextEdit(objectName="notes_editor")
        self._notes_editor.setPlaceholderText(
            _("给当前词条写点笔记…（自动保存，词库没收录的词也可以写）"))
        self._notes_editor.setAcceptRichText(False)
        self._notes_editor.textChanged.connect(self._on_note_changed)
        self._notes_editor.setEnabled(False)
        vbox.addWidget(self._notes_editor, stretch=1)

        self._refresh_conflict_badge()
        return panel

    def _refresh_conflict_badge(self):
        """冲突按钮只在有未处理冲突时出现，避免平时占地方。"""
        btn = getattr(self, "_btn_note_conflicts", None)
        if btn is None:
            return
        try:
            count = self.notes.stats()["conflicts"]
        except Exception:
            count = 0
        btn.setVisible(count > 0)
        btn.setText(_("{} 条冲突待合并").format(count) if count else "")

    def _apply_notes_visibility(self):
        """笔记面板只在「已进入某个词条」且「显示笔记」已勾选时出现。

        笔记是挂在当前词条上的：启动 / 换肤回到欢迎页时 _current_word 为空，
        没有词条就没有可写、可显示的内容，底部不该挂一个空笔记框（配置
        notes_visible 默认 True，旧逻辑在 _build_ui 里就直接显示了）。
        这里只决定实际可见性，不改配置；用户上次的选择在进入词条时恢复。
        """
        panel = getattr(self, "_notes_panel", None)
        if panel is None:
            return
        panel.setVisible(bool(self._current_word)
                         and bool(self._config["notes_visible"]))

    def _toggle_notes_panel(self, checked: bool):
        if not hasattr(self, "_notes_panel"):
            return
        checked = bool(checked)
        self._flush_note()
        self._config["notes_visible"] = checked
        self._config.save()
        self._apply_notes_visibility()
        # 配置恢复 / 代码调用也要同步标题条勾选框的状态，避免点一次没反应。
        btn = getattr(self, "_chk_notes", None)
        if btn is not None and btn.isChecked() != checked:
            btn.blockSignals(True)
            btn.setChecked(checked)
            btn.blockSignals(False)

    def _refresh_note_indicator(self):
        """刷新「显示笔记」勾选框左侧的「有笔记」小圆点。

        取代原先独立的「● 有笔记」标签：圆点只做状态标识，不改变勾选框的
        checked 状态（面板显隐仍由用户手动控制）。编辑器里的未落盘草稿
        也算有笔记，清空后立即取消圆点。颜色随主题，换肤时由
        _refresh_nav_icons() 重画。
        """
        btn = getattr(self, "_chk_notes", None)
        dot = getattr(self, "_note_dot", None)
        if btn is None or dot is None:
            return
        word = getattr(self, "_current_word", "")
        has_note = False
        if word:
            editor = getattr(self, "_notes_editor", None)
            if (getattr(self, "_note_word", None) == word
                    and not getattr(self, "_note_loading", False)
                    and editor is not None):
                has_note = bool(editor.toPlainText().strip())
            else:
                try:
                    has_note = bool((self.notes.body(word) or "").strip())
                except Exception:
                    has_note = False
        self._note_indicator_on = bool(has_note)
        # 无笔记时把圆点整个藏起来，让「显示笔记」勾选框左对齐到组首，
        # 不留下一个空位；有笔记时才显示彩色圆点，勾选框相应右移。
        color = (QColor(_theme.note_dot_color(self._current_theme_mode()))
                 if has_note else QColor(0, 0, 0, 0))
        dot.setPixmap(note_dot_icon(color).pixmap(QSize(10, 10)))
        dot.setVisible(has_note)
        tip = (_("这个词条已有笔记；勾选「显示笔记」可展开查看") if has_note
               else _("显示 / 隐藏词条下方的笔记面板（笔记会自动保存）"))
        dot.setToolTip(tip)
        btn.setToolTip(tip)

    def _refresh_library_badges(self):
        """重建标题条第二行的词汇库胶囊：最多 3 颗 + 灰色「等 N 个」。

        跟 Android ``LibraryBadge`` 同款：只认 kind=library 的本，生词本
        走 ★ 收藏不在这里显示；每颗颜色取本子自己的 BOOK_COLORS 色。
        """
        bar = getattr(self, "_library_badge_bar", None)
        if bar is None:
            return
        layout = self._library_badge_layout
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                # 先脱离父对象：deleteLater 要等事件循环，期间 findChildren
                # 仍会找到旧胶囊（换肤后拿到上一套配色）。
                widget.setParent(None)
                widget.deleteLater()

        word = getattr(self, "_current_word", "")
        groups = []
        if word:
            try:
                groups = self.wordbook.groups_of_word(word, GROUP_KIND_LIBRARY)
            except (AttributeError, TypeError):
                groups = []          # 测试桩 / 老接口：当作没收录
        if not groups:
            bar.setVisible(False)
            return

        mode = self._current_theme_mode()
        badges = [(g.name, g.color) for g in groups[:3]]
        if len(groups) > 3:
            badges.append((_("等 {} 个").format(len(groups)),
                           _theme.LIBRARY_BADGE_OVERFLOW_COLOR))
        tip = _("收录于词汇库：{}").format(
            "、".join(g.name for g in groups))
        rules = []
        for index, (name, color) in enumerate(badges):
            label = QLabel(name, objectName="entry_lib_badge")
            # 样式必须挂在父容器上、靠动态属性匹配子控件；直接给 QLabel
            # setStyleSheet 时 border-radius 在这类小标签上仍是直角。
            label.setProperty("badgeIndex", index)
            label.setToolTip(tip)
            layout.addWidget(label)
            rules.append(_theme.library_badge_qss(color, mode, index))
        bar.setStyleSheet("".join(rules))
        bar.setVisible(True)

    def _update_entry_header(self):
        """固定标题条只在有当前词条时出现，词形与按钮状态集中刷新。"""
        header = getattr(self, "_entry_header", None)
        if header is None:
            return
        word = self._current_word
        header.setVisible(bool(word))
        self._entry_headword.setText(word)
        self._entry_headword.setToolTip(word)
        self._refresh_note_indicator()
        self._refresh_library_badges()
        # 从欢迎页进入第一个词条：按配置把笔记面板展开（或保持收起）。
        self._apply_notes_visibility()

    def _open_notes_transfer(self):
        self._flush_note()
        from .notes_dialog import NotesTransferDialog
        dlg = NotesTransferDialog(self.notes, self.wordbook,
                                  theme_manager=self._theme_manager,
                                  parent=self)
        dlg.exec()
        self._refresh_conflict_badge()
        # 导入可能改写了当前词的笔记，重新加载一次，别让编辑器显示旧内容
        if self._current_word:
            self._load_note(self._current_word)

    def _open_note_conflicts(self):
        self._flush_note()
        from .notes_dialog import NoteConflictDialog
        NoteConflictDialog(self.notes, theme_manager=self._theme_manager,
                           parent=self).exec()
        self._refresh_conflict_badge()
        if self._current_word:
            self._load_note(self._current_word)

    def _on_note_changed(self):
        if self._note_loading or not self._note_word:
            return
        self._note_dirty = True
        self._notes_state.setText(_("正在保存…"))
        self._note_timer.start()
        self._refresh_note_indicator()

    def _load_note(self, word: str):
        """切换到另一个词条：先把上一条未保存的内容落盘，再加载新词笔记。"""
        self._flush_note()
        self._note_loading = True
        try:
            self._note_word = (word or "").strip()
            text = self.notes.body(self._note_word) if self._note_word else ""
            self._notes_editor.setPlainText(text)
            self._notes_editor.setEnabled(bool(self._note_word))
            self._notes_title.setText(
                _("笔记 · {}").format(self._note_word) if self._note_word
                else _("笔记"))
            self._notes_state.setText("")
            self._note_dirty = False
        finally:
            self._note_loading = False
            self._refresh_note_indicator()

    def _flush_note(self):
        """防抖到期 / 切词 / 隐藏面板 / 退出时把编辑器内容写进 SQLite。"""
        if not self._note_dirty or not self._note_word:
            return
        self._note_timer.stop()
        text = self._notes_editor.toPlainText()
        try:
            self.notes.set(self._note_word, text)
            self._note_dirty = False
            self._notes_state.setText(_("已保存"))
        except Exception as exc:
            # 不让一次写库失败打断查词；状态栏明确报错，内容仍留在编辑器里，
            # 下一轮防抖会再试一次（_note_dirty 保持 True）。
            self._notes_state.setText(_("保存失败：{}").format(exc))
        self._refresh_note_indicator()

    def do_lookup(self, word: str, push_history: bool = True,
                  sync_input: bool = True, preserve_tab: bool = False):
        """查词并渲染。

        sync_input=True 时把词条写入上方搜索框，并刷新左侧候选列表
        （历史/回车/词条内互链等默认路径保持 True）；
        左侧候选点击受设置 fill_input_on_select 控制，关闭时为 False，
        此时只显示释义、不改变搜索框，也避免候选列表被无谓刷新。

        preserve_tab=True 时保留当前选中的词典标签页（用于"词库挂载完成后
        自动重查补齐"，避免把用户正在看的那一页跳回第一个）。
        """
        word = (word or "").strip()
        if not word:
            return
        self._current_word = word
        # 笔记以「当前词条」为锚：切词时先把上一条落盘，再加载这一条的笔记。
        # 放在最前面，保证后续任何提前 return（如结果待补齐）都不会漏掉。
        self._load_note(word)
        # 固定标题条先于渲染更新：收录页 / 未收录页 / 加载中页共用同一个词形。
        self._update_entry_header()

        if sync_input:
            self._set_search_text(word)

        # 记录本次实际参与查询的词库（只有已挂载完成的才参与），
        # 供后续「新词库挂载完成 → 结果是否不完整」的判断使用。
        self._queried_dict_ids = {
            d.id for d in self._service.enabled_dicts()
            if self._service.is_mounted(d.id)
        }

        pending = self._pending_mount_count()
        self._results = self._service.lookup(word)
        mode = self._current_theme_mode()
        if self._results:
            self._setup_tabs(preserve_current=preserve_tab)
            self._render_current()
        else:
            self._tabs.blockSignals(True)
            self._tabs.hide()
            self._tabs.blockSignals(False)
            if pending:
                self._view.setHtml(loading_page(word, pending, mode),
                                   QUrl("mdx://0/"))
                self._status_info.setText(
                    _("还有 {} 部词库正在加载，完成后自动重新查询").format(pending))
            else:
                self._view.setHtml(not_found_page(word, mode), QUrl("mdx://0/"))
                self._status_info.setText(_("未找到词条"))

        if push_history:
            self._push_history(word)

        # 记录查询历史：只要打开了词条详情页就写入，包括词库未收录的
        # 自建词条页；只有用户显式关闭历史记录时才不新增。
        if self.history is not None and bool(self._config["history_enabled"]):
            self.history.record(word)
            if self._history_dialog is not None:
                self._history_dialog.refresh_if_visible()

        self._update_star()
        # 仅当搜索框内容被本次查词改变时，才刷新候选列表
        if sync_input:
            self._suggest_timer.start()

    def _setup_tabs(self, preserve_current: bool = False):
        # 重查补齐时保留用户正在看的那一页，避免被跳回第一个词典
        prev = self._tabs.currentIndex() if preserve_current else 0
        self._tabs.blockSignals(True)
        while self._tabs.count() > 0:
            self._tabs.removeTab(0)
        for r in self._results:
            self._tabs.addTab(r.dict_name)
        self._tabs.setVisible(len(self._results) > 1)
        if preserve_current and 0 <= prev < len(self._results):
            self._tabs.setCurrentIndex(prev)
        else:
            self._tabs.setCurrentIndex(0)
        self._tabs.blockSignals(False)

    def _pending_mount_count(self) -> int:
        """尚未挂载完成的启用词库数量（挂载是后台异步进行的）。"""
        return sum(
            1 for d in self._service.enabled_dicts()
            if not self._service.is_mounted(d.id)
        )

    def _render_current(self):
        if not self._results:
            return
        idx = max(self._tabs.currentIndex(), 0)
        r = self._results[idx]
        # 先把 MDD 资源（图标/CSS）内联为 data URI，绕开 mdx:// 子资源加载；
        # 同时注入 localStorage 桥，用该词典已持久化的配置作种子（重启不丢配置）
        raw = inline_resources(
            r.html(), r.dict_id, self._service,
            dict_config.get_dict_config(r.dict_id),
        )
        self._view.setHtml(entry_page(raw, r.word, self._current_theme_mode(),
                                      self._entry_target()),
                           QUrl(f"mdx://{r.dict_id}/"))
        if _THEME_DEBUG:
            _theme_debug_log(
                f"=== render word={r.word!r} dict={r.dict_id} "
                f"target={self._entry_target()} "
                f"mode={self._current_theme_mode()} ===")
            self._schedule_theme_probe()
        others = len(self._results) - 1
        pending = self._pending_mount_count()
        msg = _("词典：{}").format(r.dict_name)
        if others > 0:
            msg += _(" · 另有 {} 部词库命中").format(others)
        if pending:
            # 结果尚不完整，必须提示，否则用户会以为"这个词库查不到"。
            # 注意这里不能用 elif：命中多部词库的同时仍可能有词库在加载，
            # 那种情况下结果同样是不完整的。
            msg += _(" · 另有 {} 部词库仍在加载，完成后自动补齐").format(pending)
        self._status_info.setText(msg)

        # 调试：把词条处理前后的 HTML 与资源诊断落盘。
        # 由环境变量指定要调试的词（不写死任何词典/单词）：
        #   set TINYDICT_DEBUG_WORD=for
        _dbg_word = os.environ.get("TINYDICT_DEBUG_WORD", "").strip().lower()
        if _dbg_word and r.word.lower() == _dbg_word:
            from .resource_inliner import _MISS_LOG
            debug_dir = Path(__file__).resolve().parent.parent.parent / ".tmpwheels"
            debug_dir.mkdir(exist_ok=True)
            (debug_dir / f"debug_{r.dict_id}_before.html").write_text(
                r.html() or "", encoding="utf-8", errors="ignore")
            (debug_dir / f"debug_{r.dict_id}_after.html").write_text(
                raw or "", encoding="utf-8", errors="ignore")
            # 资源诊断：未命中的引用 + MDD 实际 key 列表
            mount = self._service._mounts.get(r.dict_id)
            mdd_keys = []
            if mount:
                for mdd in mount.mdds:
                    mdd_keys.extend(mdd._res_map.keys())
            miss_text = "\n".join(
                f"  REF={u!r}\n    tried={c}" for u, c in _MISS_LOG) or "  (无)"
            diag = (
                f"== 未命中资源（HTML 引用但 find_resource 返回 None）==\n"
                f"{miss_text}\n\n"
                f"== 当前词库 MDD 实际资源 key 数：{len(mdd_keys)} ==\n"
                f"{chr(10).join(sorted(mdd_keys)[:300])}\n"
            )
            (debug_dir / "debug_diag.txt").write_text(
                diag, encoding="utf-8", errors="ignore")

    # ---------------------------------------------------------------- 历史
    def _push_history(self, word: str):
        if self._hist_pos >= 0 and self._history[self._hist_pos] == word:
            return
        self._history = self._history[: self._hist_pos + 1]
        self._history.append(word)
        self._hist_pos = len(self._history) - 1
        self._update_nav_buttons()

    def _go_back(self):
        if self._hist_pos > 0:
            self._hist_pos -= 1
            self.do_lookup(self._history[self._hist_pos], push_history=False)
            self._update_nav_buttons()

    def _go_forward(self):
        if self._hist_pos < len(self._history) - 1:
            self._hist_pos += 1
            self.do_lookup(self._history[self._hist_pos], push_history=False)
            self._update_nav_buttons()

    def _update_nav_buttons(self):
        self._btn_back.setEnabled(self._hist_pos > 0)
        self._btn_fwd.setEnabled(
            self._hist_pos < len(self._history) - 1)

    # ------------------------------------------------------------ 生词本分组
    def _reload_groups(self):
        """生词本分组 / 生词变化时刷新 ★ 与词汇库胶囊（下拉按需重建）。"""
        self._update_star()
        self._refresh_library_badges()

    def _selected_group_id(self) -> int:
        """生词本窗口打开时默认定位到的分组（持久化在配置里）。"""
        try:
            saved = int(self._config["wordbook_group_id"])
        except (TypeError, ValueError, KeyError):
            saved = DEFAULT_GROUP_ID
        if saved <= 0:
            return DEFAULT_GROUP_ID
        # 分组可能已被删除，而配置里的旧 id 不会自动清理：
        # 直接拿它去查词会得到空列表（左栏却仍显示「全部（N）」，看着像 bug）。
        # 所以这里校验它确实存在，失效就回退到默认生词本。
        if any(g.id == saved for g in self.wordbook.groups()):
            return saved
        return DEFAULT_GROUP_ID

    def _create_group(self):
        # ★ 下拉只建生词本：词汇库不能随手新建，只能导入或转换属性。
        choice = NewGroupDialog.prompt(
            self, config=self._config, theme_manager=self._theme_manager,
            kind=GROUP_KIND_VOCAB, allow_kind_change=False)
        if choice is None:                 # 取消：保持现状
            self._reload_groups()
            return
        name, _kind = choice
        group = self.wordbook.add_group(name, GROUP_KIND_VOCAB)
        if group is None:
            QMessageBox.warning(self, _("新建生词本"),
                                _("单词本「{}」已存在。").format(name))
            self._reload_groups()
            return
        self._config["wordbook_group_id"] = group.id
        self._config.save()
        self._reload_groups()
        self._status_info.setText(_("已新建生词本「{}」").format(name))
        self.wordbook_changed.emit()       # 已打开的生词本窗口同步刷新

    # ---------------------------------------------------------------- 生词
    def _update_star(self):
        """★ 是否可见 / 是否实心：没查词时隐藏；查了词后，实心星表示
        当前词已在任一分组里（即已收藏），空心星表示尚未收藏。"""
        has_word = bool(self._current_word)
        self._btn_star.setVisible(has_word)
        # 轻量测试 harness 没有标题条；正式窗口里顺便同步标题与笔记标识。
        if hasattr(self, "_entry_header"):
            self._update_entry_header()
        if not has_word:
            return
        favorited = self.wordbook.has(self._current_word)   # 在任一分组里即为收藏
        self._star_filled = bool(favorited)
        # 图标切换只是换一张位图，不触发按钮信号；harness 没有这个方法。
        if hasattr(self, "_apply_star_icon"):
            self._apply_star_icon()
        names = self.wordbook.groups_of(self._current_word)
        self._btn_star.setToolTip(
            ((_("所属单词本：{}\n").format("、".join(names))) if names else "")
            + _("点 ★ 选择加入 / 移出哪些生词本"))

    def _build_star_menu(self):
        """点 ★ 时按需重建下拉：只列生词本属性的单词本并勾选当前词所属项。
        词汇库是锁定的归档，不在这里显示；末尾可新建生词本。"""
        menu = self._star_menu
        menu.clear()
        word = self._current_word
        if not word:
            return
        for g in self.wordbook.groups():
            if g.kind == GROUP_KIND_LIBRARY:
                continue
            act = menu.addAction(_("{}（{}）").format(g.name, g.count))
            act.setCheckable(True)
            act.setChecked(self.wordbook.has(word, g.id))
            gid = g.id
            act.triggered.connect(
                lambda checked, gid=gid: self._on_star_group(gid, checked))
        menu.addSeparator()
        new_act = menu.addAction(_("＋ 新建生词本…"))
        new_act.triggered.connect(self._create_group)

    def _on_star_group(self, gid: int, checked: bool):
        """下拉里勾选 / 取消某个分组：把当前词加入 / 移出该分组。"""
        word = self._current_word
        if not word:
            return
        if self.wordbook.is_library_group(gid):
            return                      # 词汇库锁定，任何入口都不改动它
        gname = self.wordbook.group_name(gid) or _("生词本")
        if checked:
            if self.wordbook.is_library_group(gid):
                self._status_info.setText(
                    _("「{}」是词汇库，已锁定，不能加入新词。").format(gname))
                self._update_star()
                return
            if self.wordbook.add(word, gid):
                self._status_info.setText(
                    _("已加入「{}」：{}").format(gname, word))
            else:
                self._status_info.setText(
                    _("{} 已在「{}」中").format(word, gname))
        else:
            # 取消勾选最后一个分组 = 不再收藏这个词。数据层默认会把「没有
            # 分组的词」兜底归回默认生词本（生词本窗口的「从本分组移除」需要
            # 这个不变量），但在这里那样做会变成「刚取消收藏，词又自动出现在
            # 默认生词本里」。所以 ★ 下拉一律用 rehome=False 彻底删除。
            last_group = len(self.wordbook.groups_of(word)) <= 1
            self.wordbook.remove_from_group(word, gid, rehome=False)
            self._status_info.setText(
                _("已取消收藏：{}").format(word) if last_group
                else _("已从「{}」移除：{}").format(gname, word))
        self._update_star()
        self.wordbook_changed.emit()

    # ---------------------------------------------------------------- 置顶
    def _on_pin(self, checked: bool):
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, checked)
        self.show()

    # ---------------------------------------------------------------- 对话框
    def open_dict_manager(self):
        if self._dict_dialog is None:
            self._dict_dialog = DictManagerDialog(
                self._service, config=self._config,
                theme_manager=self._theme_manager, parent=self)
            self._dict_dialog.dicts_changed.connect(self._on_dicts_changed)
        self._dict_dialog.refresh()
        self._dict_dialog.show()
        self._dict_dialog.raise_()
        self._dict_dialog.activateWindow()

    def _on_dicts_changed(self):
        self._refresh_dict_status()
        if self._current_word:
            self.do_lookup(self._current_word, push_history=False)

    def _refresh_dict_status(self):
        dicts = self._service.enabled_dicts()
        if not dicts:
            self._status_dict.setText(
                _("未启用任何词库，点击「词库」添加 .mdx 文件或词库文件夹"))
            self._status_dict.setToolTip("")
            return
        mounted = sum(1 for d in dicts if self._service.is_mounted(d.id))
        missing = [d for d in dicts
                   if self._service.mount_status(d.id) == "missing"]
        total_entries = sum(d.entry_count for d in dicts
                            if self._service.is_mounted(d.id))
        if missing:
            names = "、".join(d.name for d in missing)
            self._status_dict.setText(
                _("⚠ {} 部词库文件缺失或无法加载，"
                  "<a href='manage'>点击「词库管理」查看并修复</a>").format(
                    len(missing)))
            self._status_dict.setToolTip(
                _("缺失词库：{}\n（通常是文件夹被改名 / 移动后路径失效）\n"
                  "打开「词库管理」选中后点「修复路径…」重新指定 .mdx 文件").format(
                    names))
        elif mounted < len(dicts):
            loading = len(dicts) - mounted
            self._status_dict.setText(
                _("词库加载中 {}/{} 部（{} 部加载中） · 已就绪 {} 词条").format(
                    mounted, len(dicts), loading, total_entries))
            self._status_dict.setToolTip("")
        else:
            self._status_dict.setText(
                _("已启用 {} 部词库 · {} 词条").format(len(dicts), total_entries))
            self._status_dict.setToolTip("")

    def _on_mount_progress(self, done: int, total: int, name: str):
        self._status_dict.setText(
            _("词库加载中 {}/{}：{}").format(done, total, name))

    def _on_dict_mounted(self, dict_id: int):
        self._refresh_dict_status()
        # 词库是后台异步挂载的，挂载完成顺序不确定。若当前这次查词发生时
        # 该词库还没挂载完，它就不会出现在结果里——此时结果是不完整的，
        # 需要在它挂载完成后自动重查补齐（保留用户正在看的词典页）。
        #
        # 判断依据是「该词库是否参与了上一次查词」，而不是「结果是否为空」：
        # 后者只在所有词库都没命中时才重查，会导致「TLD 先命中、OALDPEX
        # 后挂载完」时 OALDPEX 的标签页永远不出现，只能手动重新搜索。
        if not self._current_word:
            return
        if dict_id in self._queried_dict_ids:
            return  # 已参与过上次查询，结果本就完整
        if not any(d.id == dict_id for d in self._service.enabled_dicts()):
            return  # 该词库已被禁用/移除，无需重查
        self.do_lookup(self._current_word, push_history=False,
                       preserve_tab=True)

    def open_wordbook(self):
        if self._wordbook_dialog is None:
            self._wordbook_dialog = WordbookDialog(
                self.wordbook, config=self._config,
                theme_manager=self._theme_manager, parent=self)
            self._wordbook_dialog.lookupRequested.connect(
                self.bring_up_and_lookup)
            self.wordbook_changed.connect(
                self._wordbook_dialog.refresh_if_visible)
            # 生词本窗口里改了分组 / 增删了生词 → 同步顶栏下拉框与 ★
            self._wordbook_dialog.groupsChanged.connect(self._reload_groups)
            self._wordbook_dialog.wordsChanged.connect(self._update_star)
        # 打开时定位到顶栏当前选中的分组
        self._wordbook_dialog.select_group(self._selected_group_id())
        self._wordbook_dialog.show()
        self._wordbook_dialog.raise_()
        self._wordbook_dialog.activateWindow()

    def open_history(self):
        """打开查询历史窗口（没有历史对象时直接提示，不弹空窗）。"""
        if self.history is None:
            QMessageBox.information(
                self, _("查询历史"), _("当前未启用查询历史。"))
            return
        if self._history_dialog is None:
            self._history_dialog = HistoryDialog(
                self.history, config=self._config,
                theme_manager=self._theme_manager, parent=self)
            # 不走 bring_up_and_lookup：那个会强行把主窗口抬到最前，
            # 翻历史时窗口被盖住就没法连续查看了。
            self._history_dialog.lookupRequested.connect(self.do_lookup)
        self._history_dialog.refresh()
        self._history_dialog.show()
        self._history_dialog.raise_()
        self._history_dialog.activateWindow()

    def open_settings(self):
        prev_language = str(self._config["language"])
        dlg = SettingsDialog(self._config, self)
        if dlg.exec() == SettingsDialog.DialogCode.Accepted:
            self._config.save()
            self.settings_saved.emit()
            # 没有 ThemeManager 时（少见）信号链不存在，这里直接刷新一次，
            # 保证「词条页配色」改完立即生效，而不是等下次查词。
            if self._theme_manager is None:
                self._reapply_theme(self._current_theme_mode())
            if self._tray is not None:
                self._tray.apply_config()
            # 语言切换需要整进程重启才能完全生效（所有控件都只在启动时构建一次）。
            if str(self._config["language"]) != prev_language:
                # 先把窗口几何位置和新语言落盘，新实例启动后读取
                try:
                    self._save_window_state()
                except Exception:
                    pass
                try:
                    self._config.save()
                except Exception:
                    pass
                # 先拉起新实例，再走正常退出流程（quit_requested → 隐藏托盘
                # 图标 + QApplication.quit）。不能直接杀进程，否则数据库句柄
                # 不释放，新实例开库时会 disk I/O error。
                restart_application()
                self.quit_requested.emit()

    def open_about(self):
        dlg = AboutDialog(dict_summary=self._dict_summary(), parent=self)
        dlg.exec()

    def _dict_summary(self) -> str:
        """供「关于」对话框使用的词典数量摘要，失败或为空时返回空串。"""
        try:
            enabled = list(self._service.enabled_dicts())
        except Exception:
            return ""
        if not enabled:
            return ""
        mounted = sum(1 for d in enabled
                      if self._service.is_mounted(d.id))
        return _("{} 部（{} 部已就绪）").format(len(enabled), mounted)

    # ---------------------------------------------------------------- 对外接口
    def bring_up_and_lookup(self, word: str):
        """划词取词后：唤起窗口并查询。

        窗口最小化到任务栏时，单纯 show() 不会把它恢复出来（实测
        windowState 仍是 WindowMinimized），必须先 showNormal()。
        """
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
        self.do_lookup(word)

    def set_tray(self, tray):
        self._tray = tray

    def notify(self, text: str):
        """在状态栏显示一条提示信息（全局快捷键/取词反馈等）。"""
        self._status_info.setText(text)

    # ---------------------------------------------------------------- 发音播放
    # --------------------------------------------------- 窗口几何持久化
    def _restore_window_state(self):
        """恢复上次退出时的窗口大小 / 位置 / 左右栏比例。

        保存下来的位置是屏幕坐标：如果用户之后拔掉了外接显示器，恢复出来
        的位置会落在屏幕外，表现就是"窗口消失了"。所以恢复后要检查窗口
        中心是否仍落在某个屏幕的可用区域内，不在就挪回主屏幕中央。
        """
        geo = str(self._config["window_geometry"] or "")
        if geo:
            self.restoreGeometry(QByteArray.fromBase64(geo.encode("ascii")))
            if not self._geometry_on_screen():
                self._center_on_primary_screen()
        state = str(self._config["splitter_state"] or "")
        if state and self._splitter is not None:
            self._splitter.restoreState(
                QByteArray.fromBase64(state.encode("ascii")))

    def _save_window_state(self):
        """把当前窗口几何与左右栏比例写入配置。

        挂在 aboutToQuit 上：无论从窗口关闭、托盘退出还是快捷键退出都会触发，
        比只在 closeEvent 里保存可靠（closeEvent 在"最小化到托盘"时根本不走
        退出分支）。
        """
        # 挂在 aboutToQuit 上，所以这是「退出前最后一次」可靠的落盘时机：
        # 只写在 closeEvent 里会漏掉最小化到托盘 / 托盘退出这两条路径。
        self._flush_note()
        geo = self.saveGeometry().toBase64().data().decode("ascii")
        if geo:
            self._config["window_geometry"] = geo
        if self._splitter is not None:
            state = self._splitter.saveState().toBase64().data().decode("ascii")
            if state:
                self._config["splitter_state"] = state
        self._config.save()

    def _geometry_on_screen(self) -> bool:
        """窗口中心是否落在某个屏幕的可用区域内。"""
        center = self.frameGeometry().center()
        return any(scr.availableGeometry().contains(center)
                   for scr in QGuiApplication.screens())

    def _center_on_primary_screen(self):
        """把窗口挪回主屏幕中央（几何落在屏幕外时的兜底）。"""
        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return
        avail = scr.availableGeometry()
        if avail.width() <= 0 or avail.height() <= 0:
            return
        # 注意：move() 收的是 frame 左上角的「目标坐标」，不是位移量。
        # 直接把「中心偏差」传给 move() 会把窗口推到更远的地方——
        # 必须先算出偏差，再加到当前左上角坐标上。
        delta = avail.center() - self.frameGeometry().center()
        self.move(self.pos() + delta)

    # ---------------------------------------------------------------- 关闭行为
    def closeEvent(self, event):
        if (self._config["minimize_to_tray"] and self._tray is not None
                and self._tray.is_available()):
            event.ignore()
            self.hide()
            if not self._tray_message_shown:
                self._tray_message_shown = True
                self._tray.notify_minimized()
        else:
            event.accept()
            # 未启用"最小化到托盘"：仅 accept 只是关掉窗口本身，而 app 层设了
            # setQuitOnLastWindowClosed(False)，事件循环与托盘图标仍会驻留，
            # 必须由 app 层真正退出进程。
            self.quit_requested.emit()
