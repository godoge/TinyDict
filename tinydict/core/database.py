"""SQLite 存储层（挂载式架构）。

数据库只保存轻量数据：
- dicts          : 词库注册信息（路径 / 名称 / 启用状态 / 优先级 / 挂载后的统计数）
- wordbook       : 生词本（生词本体，记录首次加入时间）
- wordbook_groups: 生词本分组
- wordbook_tags  : 生词 ↔ 分组 关联（标签式多归属：一个词可属于多个分组）
- history        : 查询历史（按词去重，记录最近查询时间与累计次数）
- notes          : 词条笔记（规范化 word_key 主键，带同步元数据与删除墓碑）
- note_sync      : 每个词的「上次与对端达成一致的内容」，三路合并的基线
- note_conflicts : 双端同时修改且无法自动合并时留下的冲突副本

词条正文与 MDD 资源**不再入库**：查询与资源渲染直接从挂载的
.mdx/.mdd 原文件按需读取（详见 core.mdx_access）。
笔记的读写与跨设备合并逻辑集中在 core.notes（这里只负责建表）。
旧的 entries / resources 表在启动时自动删除（旧版全量导入数据）。

连接管理：SQLite 连接不能跨线程复用，这里按线程维护局部连接
（threading.local），并开启 WAL 模式以支持读写并发。
"""

import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import List, Sequence, Tuple


@dataclass
class DictInfo:
    """词库元数据。"""
    id: int
    name: str
    filename: str
    encoding: str
    entry_count: int
    resource_count: int
    enabled: bool
    sort_order: int


# 分组属性：生词本（可增删词）与词汇库（锁定，不可增删）。字符串直接入库，
# 便于以后加属性时不必再做数值映射。
GROUP_KIND_VOCAB = "vocab"       # 生词本：默认属性，完全可编辑
GROUP_KIND_LIBRARY = "library"   # 词汇库：锁定，不加入也不移出单词

#: 单词本的颜色（与 Android 版 Repository.BOOK_COLORS 完全一致）。
#: 每本一个颜色，左栏图标与词条详情的词汇库胶囊都取它，两端看着是同一本。
BOOK_COLORS = (
    "#2E5BFF",   # 蓝
    "#FF9500",   # 橙
    "#34C759",   # 绿
    "#FF3B30",   # 红
    "#AF52DE",   # 紫
    "#00C7BE",   # 青
)


@dataclass
class WordGroup:
    """单词本分组。kind 区分「生词本」与「词汇库」，color 是它的图标色。"""
    id: int
    name: str
    count: int = 0
    kind: str = GROUP_KIND_VOCAB
    color: str = ""


# 分组相关的哨兵值（group_id 列只使用正整数，故用 -1 表达虚拟分组）
DEFAULT_GROUP_ID = 1   # 默认生词本：随库创建，可重命名、不可删除
ALL_GROUPS = -1        # 虚拟分组：全部生词

# 不变量：**每个生词必须至少属于一个分组**，不存在「未分组」这种状态。
# 删除分组、把词移出最后一个分组、清空分组等操作之后，若某个词不再属于任何
# 分组，统一由 _ensure_has_group / _rehome_orphans 兜底归入默认生词本；
# 唯一的例外是「从默认生词本移出 / 清空默认生词本」——此时它无处可去，
# 视为从生词本中移除（否则会立刻被塞回默认生词本，等于操作无效）。

_DEFAULT_GROUP_NAME = "默认生词本"
# 旧版本里默认本叫「默认生词本」：老备份会带这个名字，恢复时映射到默认本，
# 避免凭空多出一个「默认生词本」；已重命名的默认本不受影响。
_LEGACY_DEFAULT_GROUP_NAME = "默认分组"


_SCHEMA = """
DROP TABLE IF EXISTS entries;
DROP TABLE IF EXISTS resources;
CREATE TABLE IF NOT EXISTS dicts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    filename TEXT NOT NULL,
    encoding TEXT DEFAULT 'utf-8',
    entry_count INTEGER DEFAULT 0,
    resource_count INTEGER DEFAULT 0,
    enabled INTEGER DEFAULT 1,
    sort_order INTEGER DEFAULT 0,
    imported_at TEXT
);
CREATE TABLE IF NOT EXISTS wordbook(
    word TEXT PRIMARY KEY,
    added_at TEXT
);
CREATE TABLE IF NOT EXISTS wordbook_groups(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    sort_order INTEGER DEFAULT 0,
    created_at TEXT,
    kind TEXT NOT NULL DEFAULT 'vocab',
    color TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS wordbook_tags(
    word TEXT NOT NULL,
    group_id INTEGER NOT NULL,
    added_at TEXT,
    PRIMARY KEY(word, group_id)
);
CREATE INDEX IF NOT EXISTS idx_wordbook_tags_group ON wordbook_tags(group_id);
CREATE TABLE IF NOT EXISTS history(
    word TEXT PRIMARY KEY,
    queried_at TEXT NOT NULL,
    times INTEGER DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_history_time ON history(queried_at DESC);

-- 词条笔记。word_key 是 NFKC + casefold + 折叠空白后的规范化键，
-- 避免「Apple / apple / Ａｐｐｌｅ」分裂成三条（生词本已有这个历史问题）。
-- deleted 是墓碑：删笔记只置位、不物理删行，否则「一端删除」在另一端
-- 导入旧备份时会被当成「新增」而复活。
CREATE TABLE IF NOT EXISTS notes(
    word_key    TEXT PRIMARY KEY,
    word        TEXT NOT NULL,
    body        TEXT NOT NULL DEFAULT '',
    created_at  TEXT,
    updated_at  TEXT NOT NULL,
    device_id   TEXT NOT NULL DEFAULT '',
    revision    INTEGER NOT NULL DEFAULT 1,
    deleted     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notes_updated ON notes(updated_at DESC);

-- 三路合并基线：导出 / 成功合并后，把「双方一致的内容」记在这里。
-- 下次导入时用 base 判断「是只有一端改了，还是两端都改了」。
CREATE TABLE IF NOT EXISTS note_sync(
    word_key     TEXT PRIMARY KEY,
    base_body    TEXT NOT NULL DEFAULT '',
    base_deleted INTEGER NOT NULL DEFAULT 0,
    peer_id      TEXT NOT NULL DEFAULT '',
    synced_at    TEXT
);

-- 冲突副本：两端都改过时默认保留本地，远端内容完整存这里供人工合并，
-- 绝不静默丢弃。resolved=1 表示已处理（保留记录便于回溯）。
CREATE TABLE IF NOT EXISTS note_conflicts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    word_key TEXT NOT NULL,
    word TEXT NOT NULL,
    local_body TEXT NOT NULL DEFAULT '',
    remote_body TEXT NOT NULL DEFAULT '',
    local_updated_at TEXT,
    remote_updated_at TEXT,
    peer_id TEXT,
    created_at TEXT,
    resolved INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_note_conflicts_open
    ON note_conflicts(resolved, created_at DESC);
"""


def _configure_pragmas(c: sqlite3.Connection) -> None:
    """设置连接参数。**任何失败都不能让启动崩掉**。

    WAL 只是读写并发的性能优化，不是运行必需。但切换语言重启时，旧进程
    可能还没释放数据库文件句柄，此时新进程执行 PRAGMA journal_mode=WAL
    会抛 sqlite3.OperationalError: disk I/O error——如果这里不兜住，
    表现就是「重启后软件直接报错起不来」。

    所以：失败时重试几次（等旧进程退出），仍失败就退回 SQLite 默认的
    日志模式继续运行，功能完全不受影响。
    """
    try:
        c.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.Error:
        pass
    for _ in range(5):
        try:
            c.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.Error:
            # 旧进程可能正在退出，稍等再试
            time.sleep(0.2)


class Database:
    def __init__(self, path):
        self._path = str(path)
        self._local = threading.local()
        try:
            self._init_schema()
        except sqlite3.Error:
            # 打不开就自愈，绝不让「数据库异常」变成「软件启动不了」
            self._recover()

    # ---------------------------------------------------------------- 自愈
    def _recover(self):
        """打开 / 初始化失败后的自愈流程。

        常见诱因：进程被强杀（或崩溃）时 -wal / -shm 残留损坏，此后无论
        只读还是读写都报 disk I/O error，而主库文件本身是完好的。

        策略（由轻到重，尽量保住数据）：
        1. 隔离损坏的 -wal / -shm 后重试一次；
        2. 仍失败才把整个库改名隔离、重建空库。
        """
        self._drop_local_conn()
        if self._quarantine_wal_files():
            try:
                self._init_schema()
                return
            except sqlite3.Error:
                pass
        self._drop_local_conn()
        self._quarantine_db()
        self._init_schema()

    def _drop_local_conn(self):
        """丢弃当前线程缓存的连接（自愈时必须重开，不能复用坏连接）。"""
        c = getattr(self._local, "conn", None)
        if c is not None:
            try:
                c.close()
            except sqlite3.Error:
                pass
        self._local.conn = None

    def _quarantine_wal_files(self) -> bool:
        """把 -wal / -shm 改名隔离；只要成功挪走任意一个就返回 True。"""
        moved = False
        for suffix in ("-wal", "-shm"):
            p = self._path + suffix
            if os.path.exists(p):
                try:
                    os.replace(p, p + ".corrupt")
                    moved = True
                except OSError:
                    pass
        return moved

    def _quarantine_db(self):
        """把整个数据库改名隔离，接下来 _init_schema 会新建一个空库。"""
        if os.path.exists(self._path):
            try:
                os.replace(self._path, self._path + ".corrupt")
            except OSError:
                pass

    # ------------------------------------------------------------------ 连接
    def conn(self) -> sqlite3.Connection:
        """返回当前线程的数据库连接（惰性创建）。"""
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self._path, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            _configure_pragmas(c)
            self._local.conn = c
        return c

    def _init_schema(self):
        with self.conn():
            self.conn().executescript(_SCHEMA)
        self._migrate_wordbook_groups()

    def _migrate_wordbook_groups(self):
        """生词本分组迁移。

        - 确保默认生词本存在（id=1，旧库升级时补建）；
        - 旧版升级：把「没有任何分组关联」的生词归入默认生词本，避免升级后
          生词全部掉进「未分组」而看起来像丢数据。

        注意：旧数据迁移**只能执行一次**（用 PRAGMA user_version 记录）。
        若每次启动都跑，已经从默认生词本移出的词会被重新塞回去，
        「移出默认生词本」这个操作就永远失效。
        """
        c = self.conn()
        now = datetime.now().isoformat(timespec="seconds")
        exists = c.execute(
            "SELECT 1 FROM wordbook_groups WHERE id=?", (DEFAULT_GROUP_ID,)
        ).fetchone()
        if exists is None:
            c.execute(
                "INSERT INTO wordbook_groups(id, name, sort_order, created_at)"
                " VALUES(?,?,?,?)",
                (DEFAULT_GROUP_ID, _DEFAULT_GROUP_NAME, 0, now),
            )
        version = c.execute("PRAGMA user_version").fetchone()[0] or 0
        if version < 1:
            self._rehome_orphans(c, now)
            c.execute("PRAGMA user_version=1")
        if version < 2:
            # v2：取消「未分组」——历史上因删除分组而遗留的孤儿词全部归入
            # 默认生词本。同样只能执行一次（user_version 兜底），否则用户后来
            # 移出默认生词本的词会在下次启动时被重新塞回去。
            self._rehome_orphans(c, now)
            c.execute("PRAGMA user_version=2")
        if version < 3:
            # v3：分组加「生词本 / 词汇库」属性。旧库的分组一律是生词本，
            # 保持升级前后行为完全一致；词汇库是新增能力，不会被自动套用。
            cols = {r[1] for r in c.execute(
                "PRAGMA table_info(wordbook_groups)").fetchall()}
            if "kind" not in cols:
                c.execute(
                    "ALTER TABLE wordbook_groups"
                    " ADD COLUMN kind TEXT NOT NULL DEFAULT 'vocab'")
            c.execute("PRAGMA user_version=3")
        if version < 4:
            # v4：默认本改名「默认分组」→「默认生词本」。只改还没被用户
            # 重命名的那一个；若库里已有同名的普通本，保留原名避免撞 UNIQUE。
            taken = c.execute(
                "SELECT 1 FROM wordbook_groups WHERE name=? AND id<>?",
                (_DEFAULT_GROUP_NAME, DEFAULT_GROUP_ID)).fetchone()
            if taken is None:
                c.execute(
                    "UPDATE wordbook_groups SET name=? WHERE id=? AND name=?",
                    (_DEFAULT_GROUP_NAME, DEFAULT_GROUP_ID,
                     _LEGACY_DEFAULT_GROUP_NAME))
            c.execute("PRAGMA user_version=4")
        if version < 5:
            # v5：每个单词本一个颜色（对齐 Android 的 BOOK_COLORS）。旧库
            # 逐本按「最少使用」分配，颜色稳定落到数据里，之后不再重排。
            cols = {r[1] for r in c.execute(
                "PRAGMA table_info(wordbook_groups)").fetchall()}
            if "color" not in cols:
                c.execute(
                    "ALTER TABLE wordbook_groups"
                    " ADD COLUMN color TEXT NOT NULL DEFAULT ''")
            for gid in [r[0] for r in c.execute(
                    "SELECT id FROM wordbook_groups"
                    " WHERE color IS NULL OR color='' ORDER BY sort_order, id"
            ).fetchall()]:
                c.execute("UPDATE wordbook_groups SET color=? WHERE id=?",
                          (self._pick_group_color(c), gid))
            c.execute("PRAGMA user_version=5")
        c.commit()

    @staticmethod
    def _rehome_orphans(c, now: str) -> int:
        """把「不属于任何分组」的生词归入默认生词本，返回新增的关联条数。"""
        cur = c.execute(
            "INSERT OR IGNORE INTO wordbook_tags(word, group_id, added_at)"
            " SELECT w.word, ?, COALESCE(w.added_at, ?) FROM wordbook w"
            " WHERE NOT EXISTS("
            "SELECT 1 FROM wordbook_tags t WHERE t.word=w.word)",
            (DEFAULT_GROUP_ID, now))
        return cur.rowcount or 0

    @staticmethod
    def _ensure_has_group(c, word: str, removed_group_id: int,
                          rehome: bool = True):
        """保证 word 至少属于一个分组（在「移出分组」之后调用）。

        rehome=True（默认，生词本窗口的「从本分组移除 / 清空 / 删除分组」）：
            移出普通分组 → 归入默认生词本；从默认生词本移出 → 彻底删除。
        rehome=False（★ 下拉取消勾选）：取消最后一个分组就是「不想收藏了」，
            一律彻底删除，不再兜底归入默认生词本——否则用户会看到刚取消的
            收藏又自动出现在默认生词本里。
        词汇库分组根本不允许移出词，所以这里不再需要 from_library 兜底。
        """
        row = c.execute(
            "SELECT 1 FROM wordbook_tags WHERE word=? LIMIT 1", (word,)
        ).fetchone()
        if row is not None:
            return
        if rehome and removed_group_id != DEFAULT_GROUP_ID:
            c.execute(
                "INSERT OR IGNORE INTO wordbook_tags(word, group_id, added_at)"
                " VALUES(?,?,?)",
                (word, DEFAULT_GROUP_ID,
                 datetime.now().isoformat(timespec="seconds")))
        else:
            c.execute("DELETE FROM wordbook WHERE word=?", (word,))

    # ------------------------------------------------------------------ 词库
    def list_dicts(self) -> List[DictInfo]:
        rows = self.conn().execute(
            "SELECT id, name, filename, encoding, entry_count, resource_count,"
            " enabled, sort_order FROM dicts ORDER BY sort_order, id"
        ).fetchall()
        return [
            DictInfo(
                id=r["id"], name=r["name"], filename=r["filename"],
                encoding=r["encoding"] or "utf-8",
                entry_count=r["entry_count"] or 0,
                resource_count=r["resource_count"] or 0,
                enabled=bool(r["enabled"]), sort_order=r["sort_order"] or 0,
            )
            for r in rows
        ]

    def next_sort_order(self) -> int:
        row = self.conn().execute(
            "SELECT COALESCE(MAX(sort_order), 0) FROM dicts"
        ).fetchone()
        return (row[0] or 0) + 1

    def add_dict(self, name: str, filename: str, encoding: str) -> int:
        cur = self.conn().execute(
            "INSERT INTO dicts(name, filename, encoding, sort_order, imported_at)"
            " VALUES(?,?,?,?,?)",
            (name, filename, encoding, self.next_sort_order(),
             datetime.now().isoformat(timespec="seconds")),
        )
        self.conn().commit()
        return cur.lastrowid

    def update_dict_counts(self, dict_id: int, entry_count: int, resource_count: int):
        """挂载完成后回填统计数（词条数 / 资源数，来自原文件）。"""
        self.conn().execute(
            "UPDATE dicts SET entry_count=?, resource_count=? WHERE id=?",
            (entry_count, resource_count, dict_id),
        )
        self.conn().commit()

    def remove_dict(self, dict_id: int):
        """取消注册词库（词条本就在原文件中，无需清理数据）。"""
        self.conn().execute(
            "DELETE FROM dicts WHERE id=?", (dict_id,))
        self.conn().commit()

    def set_enabled(self, dict_id: int, enabled: bool):
        self.conn().execute(
            "UPDATE dicts SET enabled=? WHERE id=?", (1 if enabled else 0, dict_id)
        )
        self.conn().commit()

    def set_filename(self, dict_id: int, filename: str):
        """修复路径：更新词库注册的文件位置（文件改名 / 移动后）。"""
        self.conn().execute(
            "UPDATE dicts SET filename=? WHERE id=?", (filename, dict_id)
        )
        self.conn().commit()

    def set_name(self, dict_id: int, name: str):
        """更新词库显示名（占位符修复 / 用户重命名场景）。"""
        self.conn().execute(
            "UPDATE dicts SET name=? WHERE id=?", (name, dict_id)
        )
        self.conn().commit()

    def reorder(self, ordered_ids: Sequence[int]):
        """按给定顺序重写 sort_order（ordered_ids 即优先级从高到低）。"""
        c = self.conn()
        for pos, dict_id in enumerate(ordered_ids, start=1):
            c.execute("UPDATE dicts SET sort_order=? WHERE id=?", (pos, dict_id))
        c.commit()

    def find_dict_by_filename(self, filename: str) -> List[DictInfo]:
        return [d for d in self.list_dicts() if d.filename == filename]

    def unique_dict_name(self, name: str) -> str:
        """同名词库自动追加序号，保证界面展示可区分。"""
        existing = {d.name for d in self.list_dicts()}
        if name not in existing:
            return name
        n = 2
        while f"{name} ({n})" in existing:
            n += 1
        return f"{name} ({n})"

    # ------------------------------------------------------------ 生词本分组
    @staticmethod
    def _pick_group_color(c) -> str:
        """给新单词本取色：优先当前用得最少的，并列按色板顺序取第一个。

        与 Android ``pickBookColor`` 的「最少使用」规则一致；差别只在并列时
        这里取固定顺序而不是随机——颜色要能稳定写进备份和回归测试。
        """
        counts = {row[0]: row[1] for row in c.execute(
            "SELECT color, COUNT(*) FROM wordbook_groups"
            " WHERE color IS NOT NULL AND color<>'' GROUP BY color"
        ).fetchall()}
        least = min((counts.get(color, 0) for color in BOOK_COLORS),
                    default=0)
        return next(color for color in BOOK_COLORS
                    if counts.get(color, 0) == least)

    def group_list(self) -> List[WordGroup]:
        """返回全部分组（含生词数、属性、图标色），按界面顺序排序。"""
        rows = self.conn().execute(
            "SELECT g.id, g.name, g.kind, g.color,"
            " (SELECT COUNT(*) FROM wordbook_tags t WHERE t.group_id=g.id) AS cnt"
            " FROM wordbook_groups g ORDER BY g.sort_order, g.id"
        ).fetchall()
        return [WordGroup(id=r["id"], name=r["name"], count=r["cnt"] or 0,
                          kind=r["kind"] or GROUP_KIND_VOCAB,
                          color=r["color"] or "")
                for r in rows]

    def wordbook_groups_of_word(self, word: str,
                                kind: str = "") -> List[WordGroup]:
        """该词所属单词本（按界面顺序），kind 非空时只取该属性的本。

        词条详情的词汇库胶囊用它：只认词汇库，生词本走 ★ 收藏，不混在一起。
        """
        word = (word or "").strip()
        if not word:
            return []
        sql = (
            "SELECT g.id, g.name, g.kind, g.color,"
            " (SELECT COUNT(*) FROM wordbook_tags x WHERE x.group_id=g.id) AS cnt"
            " FROM wordbook_groups g"
            " JOIN wordbook_tags t ON t.group_id=g.id"
            " WHERE t.word=?"
        )
        params: list = [word]
        if kind in (GROUP_KIND_VOCAB, GROUP_KIND_LIBRARY):
            sql += " AND g.kind=?"
            params.append(kind)
        sql += " ORDER BY g.sort_order, g.id"
        rows = self.conn().execute(sql, params).fetchall()
        return [WordGroup(id=r["id"], name=r["name"], count=r["cnt"] or 0,
                          kind=r["kind"] or GROUP_KIND_VOCAB,
                          color=r["color"] or "")
                for r in rows]

    def _group_next_sort_order(self) -> int:
        row = self.conn().execute(
            "SELECT COALESCE(MAX(sort_order), 0) FROM wordbook_groups"
        ).fetchone()
        return (row[0] or 0) + 1

    def group_add(self, name: str, kind: str = GROUP_KIND_VOCAB,
                  color: str = ""):
        """新建分组，成功返回新 id，重名返回 None。

        kind 只接受 GROUP_KIND_LIBRARY，其余一律按生词本处理，避免脏值
        让「词汇库才禁删」的判断失效。color 缺省时按「最少使用」自动取色。
        """
        kind = (GROUP_KIND_LIBRARY if kind == GROUP_KIND_LIBRARY
                else GROUP_KIND_VOCAB)
        c = self.conn()
        color = str(color or "").upper()
        if color not in BOOK_COLORS:
            color = self._pick_group_color(c)
        try:
            cur = c.execute(
                "INSERT INTO wordbook_groups"
                "(name, sort_order, created_at, kind, color)"
                " VALUES(?,?,?,?,?)",
                (name, self._group_next_sort_order(),
                 datetime.now().isoformat(timespec="seconds"), kind, color),
            )
            c.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None  # 重名

    def group_set_kind(self, group_id: int, kind: str) -> bool:
        """切换分组属性；返回是否真的更新了。非法 kind 直接拒绝。"""
        if kind not in (GROUP_KIND_VOCAB, GROUP_KIND_LIBRARY):
            return False
        cur = self.conn().execute(
            "UPDATE wordbook_groups SET kind=? WHERE id=?", (kind, group_id))
        self.conn().commit()
        return cur.rowcount > 0

    def group_kind(self, group_id: int) -> str:
        """取分组属性；分组不存在时按生词本处理（不禁用任何操作）。"""
        row = self.conn().execute(
            "SELECT kind FROM wordbook_groups WHERE id=?", (group_id,)
        ).fetchone()
        return (row[0] if row and row[0] else GROUP_KIND_VOCAB)

    def group_rename(self, group_id: int, name: str) -> bool:
        try:
            self.conn().execute(
                "UPDATE wordbook_groups SET name=? WHERE id=?", (name, group_id))
            self.conn().commit()
            return True
        except sqlite3.IntegrityError:
            return False  # 重名

    def group_remove(self, group_id: int, with_words: bool = False) -> int:
        """删除单词本，返回受影响的生词条数。

        with_words=False：仅删归属，词本体保留——只属于本分组的词会归入
                         默认生词本（不允许出现「未分组」的生词）。
        with_words=True ：直接删掉这些词本体和它们在所有单词本里的归属，
                         不再塞回默认生词本（UI 的「删除单词本」走这条）。
                         词汇库里的词仍受保护：只解除本分组归属，本体保留。
        """
        c = self.conn()
        words = [r[0] for r in c.execute(
            "SELECT word FROM wordbook_tags WHERE group_id=?", (group_id,)
        ).fetchall()]
        # 词汇库里的词受保护：即使删的是它所在的单词本，也不删词本体，
        # 只解除它在本分组的关联（其它归属与收藏时间原样保留）。
        # 判断要在删除分组之前做（删后查不到 kind）。
        group_is_library = c.execute(
            "SELECT 1 FROM wordbook_groups WHERE id=? AND kind=?",
            (group_id, GROUP_KIND_LIBRARY)).fetchone() is not None
        if with_words:
            for w in words:
                c.execute(
                    "DELETE FROM wordbook_tags WHERE word=? AND group_id=?",
                    (w, group_id))
                # 词汇库里的词受保护，不能删本体；跨组归属的词还有别的本，
                # 也保留。只有「仅属于这个被删本」的词才直接删掉，不塞回
                # 默认生词本。
                in_library = group_is_library or c.execute(
                    "SELECT 1 FROM wordbook_tags t"
                    " JOIN wordbook_groups g ON g.id=t.group_id"
                    " WHERE t.word=? AND g.kind=? LIMIT 1",
                    (w, GROUP_KIND_LIBRARY)).fetchone() is not None
                if in_library:
                    continue
                still_has_group = c.execute(
                    "SELECT 1 FROM wordbook_tags WHERE word=? LIMIT 1",
                    (w,)).fetchone() is not None
                if not still_has_group:
                    c.execute("DELETE FROM wordbook WHERE word=?", (w,))
        else:
            c.execute("DELETE FROM wordbook_tags WHERE group_id=?", (group_id,))
        # 词汇库词只解除了本分组归属：若它仅属于这个被删的本，会变成孤儿，
        # 统一兜底归入默认生词本（不能删词本体，也不能让它无归属）。
        self._rehome_orphans(c, datetime.now().isoformat(timespec="seconds"))
        c.execute("DELETE FROM wordbook_groups WHERE id=?", (group_id,))
        c.commit()
        return len(words)

    def group_reorder(self, ordered_ids: Sequence[int]):
        c = self.conn()
        for pos, group_id in enumerate(ordered_ids, start=1):
            c.execute("UPDATE wordbook_groups SET sort_order=? WHERE id=?",
                      (pos, group_id))
        c.commit()

    # ------------------------------------------------------------------ 生词本
    def wordbook_add(self, word: str, group_id: int = None,
                     added_at: str = None,
                     allow_library: bool = False) -> bool:
        """把生词加入生词本并归入 group_id（默认生词本）。

        added_at 由导入备份 / CSV 时传入（ISO 8601 秒级字符串），None 表示用
        当前时间；表里已有这个词时 INSERT OR IGNORE 不会覆盖它原有的时间。

        返回 True 表示「新加入了该分组」；词已在生词本中但不在该分组时同样
        返回 True（多分组模型下，加入新分组是有意义的操作）。
        """
        return self.wordbook_add_rows(
            [(word, added_at or "")], group_id, allow_library) > 0

    def wordbook_add_rows(self, rows: Sequence[Tuple[str, str]],
                          group_id: int,
                          allow_library: bool = False) -> int:
        """批量把 ``(生词, 加入时间)`` 加入同一分组，返回新增的关联条数。

        每行用自己的时间：从 CSV 导入时可以保留文件里记录的收藏时间，而不是
        全部改成「导入那一刻」。时间为空的行回退到当前时间；整批只提交一次。
        """
        gid = group_id if group_id else DEFAULT_GROUP_ID
        c = self.conn()
        # 词汇库是归档区：一旦设为该属性就锁定，既不能加入新词，也不能
        # 为它新建词本体。放到最前面拦截，★ 勾选 / 加入分组 / 导入都绕不过。
        # 唯一例外是 allow_library=True（备份 / 备份式 CSV 恢复）：那是在
        # 还原已有词汇库的词，不是日常往锁定归档里加新词。
        if not allow_library and c.execute(
                "SELECT 1 FROM wordbook_groups WHERE id=? AND kind=?",
                (gid, GROUP_KIND_LIBRARY)).fetchone() is not None:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        added = 0
        for raw_word, raw_time in rows:
            word = (raw_word or "").strip()
            if not word:
                continue
            stamp = (raw_time or "").strip() or now
            c.execute(
                "INSERT OR IGNORE INTO wordbook(word, added_at) VALUES(?,?)",
                (word, stamp))
            cur = c.execute(
                "INSERT OR IGNORE INTO wordbook_tags(word, group_id, added_at)"
                " VALUES(?,?,?)", (word, gid, stamp))
            added += cur.rowcount
        c.commit()
        return added

    def wordbook_add_words(self, words: Sequence[str], group_id: int,
                           allow_library: bool = False) -> int:
        """批量加入分组，返回新增的关联条数（已在该分组的跳过）。

        ``allow_library=True`` 只给导入路径用：导入本身就是建立 / 填充
        词汇库的方式，与备份恢复同等语义。
        """
        return self.wordbook_add_rows(
            [(w, "") for w in words], group_id, allow_library)

    def wordbook_remove(self, word: str) -> bool:
        """从单词本彻底删除（含全部分组关联）。

        词汇库里的词受保护：只要它还属于任一词汇库分组，就拒绝删除并返回
        False。这是防止「全部」视图选中词汇库词后误删的兜底。
        """
        c = self.conn()
        if c.execute(
                "SELECT 1 FROM wordbook_tags t"
                " JOIN wordbook_groups g ON g.id=t.group_id"
                " WHERE t.word=? AND g.kind=? LIMIT 1",
                (word, GROUP_KIND_LIBRARY)).fetchone() is not None:
            return False
        c.execute("DELETE FROM wordbook_tags WHERE word=?", (word,))
        cur = c.execute("DELETE FROM wordbook WHERE word=?", (word,))
        c.commit()
        return cur.rowcount > 0

    def wordbook_remove_from_group(self, word: str, group_id: int,
                                   rehome: bool = True) -> bool:
        """把生词移出指定分组。

        移出后若它不再属于任何分组：默认（rehome=True，生词本窗口用）从
        普通分组移出会归入默认生词本，从默认生词本移出则彻底删除；
        rehome=False（★ 下拉取消勾选）则一律彻底删除，不再塞回默认生词本。
        词汇库分组完全锁定：直接拒绝移出，词本体和归属都不动。
        """
        word = (word or "").strip()
        c = self.conn()
        if c.execute(
                "SELECT 1 FROM wordbook_groups WHERE id=? AND kind=?",
                (group_id, GROUP_KIND_LIBRARY)).fetchone() is not None:
            return False
        cur = c.execute(
            "DELETE FROM wordbook_tags WHERE word=? AND group_id=?",
            (word, group_id))
        if cur.rowcount:
            self._ensure_has_group(c, word, group_id, rehome)
        c.commit()
        return cur.rowcount > 0

    def wordbook_remove_words_from_group(self, words: Sequence[str],
                                         group_id: int) -> int:
        c = self.conn()
        if c.execute(
                "SELECT 1 FROM wordbook_groups WHERE id=? AND kind=?",
                (group_id, GROUP_KIND_LIBRARY)).fetchone() is not None:
            return 0                     # 词汇库锁定，一个词都不许移出
        removed = 0
        for raw in words:
            word = (raw or "").strip()
            if not word:
                continue
            cur = c.execute(
                "DELETE FROM wordbook_tags WHERE word=? AND group_id=?",
                (word, group_id))
            if cur.rowcount:
                removed += cur.rowcount
                self._ensure_has_group(c, word, group_id, True)
        c.commit()
        return removed

    def is_word_in_library(self, word: str) -> bool:
        """词是否属于任一「词汇库」分组——属于则禁止彻底删除。

        一个词可同时属于生词本与词汇库分组；只要落在词汇库里就受保护，
        这是「词汇库不可删除单词」的最底层保证，防止「全部」视图或旧调用
        绕过 UI 的按钮禁用。
        """
        return self.conn().execute(
            "SELECT 1 FROM wordbook_tags t"
            " JOIN wordbook_groups g ON g.id=t.group_id"
            " WHERE t.word=? AND g.kind=? LIMIT 1",
            (word, GROUP_KIND_LIBRARY)).fetchone() is not None

    def wordbook_clear(self, group_id: int = ALL_GROUPS):
        """清空：默认清空整个单词本；指定分组时只清空该分组。

        清空某个分组后，只属于它的词自动归入默认生词本；
        清空默认生词本时，只属于默认生词本的词会被彻底删除。
        **词汇库分组里的词不会被清空**（无论整体还是指定该分组）——
        这是「词汇库不可删」的兜底，UI 层也会禁用相应按钮。
        """
        c = self.conn()
        if group_id == ALL_GROUPS or group_id <= 0:
            # 先记下受保护的词，删完再只把它们插回来，避免 JOIN 删除的
            # 复杂 SQL；词汇库词原本的分组归属与收藏时间一并保留。
            keep = c.execute(
                "SELECT t.word, t.group_id, t.added_at FROM wordbook_tags t"
                " JOIN wordbook_groups g ON g.id=t.group_id"
                " WHERE g.kind=?", (GROUP_KIND_LIBRARY,)).fetchall()
            c.execute("DELETE FROM wordbook_tags")
            c.execute("DELETE FROM wordbook")
            for row in keep:
                c.execute(
                    "INSERT OR IGNORE INTO wordbook(word, added_at)"
                    " VALUES(?,?)", (row["word"], row["added_at"]))
                c.execute(
                    "INSERT OR IGNORE INTO wordbook_tags(word, group_id, added_at)"
                    " VALUES(?,?,?)",
                    (row["word"], row["group_id"], row["added_at"]))
        else:
            c.execute("DELETE FROM wordbook_tags WHERE group_id=?", (group_id,))
            if group_id == DEFAULT_GROUP_ID:
                c.execute("DELETE FROM wordbook WHERE NOT EXISTS("
                          "SELECT 1 FROM wordbook_tags t"
                          " WHERE t.word=wordbook.word)")
            else:
                self._rehome_orphans(
                    c, datetime.now().isoformat(timespec="seconds"))
        c.commit()

    def wordbook_has(self, word: str, group_id: int = None) -> bool:
        """group_id 为空时判断是否在生词本中，否则判断是否在该分组中。"""
        c = self.conn()
        if group_id is None:
            row = c.execute(
                "SELECT 1 FROM wordbook WHERE word=? COLLATE NOCASE", (word,)
            ).fetchone()
        else:
            row = c.execute(
                "SELECT 1 FROM wordbook_tags WHERE word=? COLLATE NOCASE"
                " AND group_id=?", (word, group_id)
            ).fetchone()
        return row is not None

    def wordbook_groups_of(self, word: str) -> List[str]:
        """返回该生词所属的全部分组名（按分组顺序）。"""
        rows = self.conn().execute(
            "SELECT g.name FROM wordbook_tags t"
            " JOIN wordbook_groups g ON g.id=t.group_id"
            " WHERE t.word=? COLLATE NOCASE"
            " ORDER BY g.sort_order, g.id", (word,)
        ).fetchall()
        return [r[0] for r in rows]

    def wordbook_list(self, group_id: int = ALL_GROUPS,
                      keyword: str = "", kind: str = "") -> List[tuple]:
        """返回 [(word, added_at)]，按加入时间倒序。

        group_id: ALL_GROUPS(-1) 为全部；正整数为指定分组（0 及非法值按全部处理）。
        keyword: 非空时只返回包含该片段的词（不区分大小写，按字面匹配）。
        kind: 非空时只返回至少属于一个该属性分组的词（生词本 / 词汇库 tab 用）。
        """
        # added_at 只精确到秒，同一秒内加入的词用 rowid 兜底，
        # 保证「最新加入排最前」稳定成立（否则同秒词的顺序由存储布局决定）。
        c = self.conn()
        kw = (keyword or "").strip()
        all_groups = group_id == ALL_GROUPS or group_id <= 0
        table = "wordbook" if all_groups else "wordbook_tags"
        conds, params = [], []
        if not all_groups:
            conds.append("w.group_id=?")
            params.append(group_id)
        if kw:
            # 用户搜的是「字面片段」，不是 SQL 通配符：% / _ / \ 一律转义，
            # 否则输入一个 % 就会把所有词都列出来。
            escaped = (kw.replace("\\", "\\\\")
                         .replace("%", "\\%")
                         .replace("_", "\\_"))
            conds.append("w.word COLLATE NOCASE LIKE ? ESCAPE '\\'")
            params.append(f"%{escaped}%")
        if kind:
            conds.append(
                "EXISTS (SELECT 1 FROM wordbook_tags t"
                " JOIN wordbook_groups g ON g.id=t.group_id"
                " WHERE t.word=w.word AND g.kind=?)")
            params.append(kind)
        sql = f"SELECT w.word, w.added_at FROM {table} AS w"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY w.added_at DESC, w.rowid DESC"
        rows = c.execute(sql, params).fetchall()
        return [(r[0], r[1] or "") for r in rows]

    def wordbook_export(
            self, group_id: int = ALL_GROUPS
    ) -> List[Tuple[str, str, List[str], List[str]]]:
        """导出用：``[(word, added_at, [分组名…], [各分组时间…])]``。

        后两个列表一一对应：``wordbook_tags.added_at`` 记的是这个词加进
        **该分组**的时间，与 Android ``word_book_ref.addedAt`` 同语义。
        选了某一分组时，导出的是这一组的词，但它在别的分组里的归属和时间
        也要一起带出去，否则导入后会丢分组（与 Android 的 EXISTS 筛选一致）。

        分组归属和时间用一条查询取全后在内存里拼装，避免逐词查库。
        """
        rows = self.wordbook_list(group_id)
        if not rows:
            return []
        tagged = self.conn().execute(
            "SELECT t.word, g.name, COALESCE(t.added_at, '')"
            " FROM wordbook_tags t"
            " JOIN wordbook_groups g ON g.id=t.group_id"
            " ORDER BY g.sort_order, g.id"
        ).fetchall()
        by_word: dict = {}
        for word, name, stamp in tagged:
            entry = by_word.setdefault(word, ([], []))
            entry[0].append(name)
            entry[1].append(stamp)
        out = []
        for w, a in rows:
            names, times = by_word.get(w, ([], []))
            out.append((w, a, names, times))
        return out

    def wordbook_stats(self) -> dict:
        """一次性取回界面需要的计数：{'all':n, 'groups':{id:n}}。"""
        c = self.conn()
        total = c.execute("SELECT COUNT(*) FROM wordbook").fetchone()[0] or 0
        rows = c.execute(
            "SELECT group_id, COUNT(*) FROM wordbook_tags GROUP BY group_id"
        ).fetchall()
        return {"all": total, "groups": {r[0]: r[1] for r in rows}}

    # -------------------------------------------------------------- 查询历史
    def history_record(self, word: str, limit: int) -> bool:
        """记录一次查询：已存在则刷新时间并累加次数，否则新增。

        按词去重（大小写不敏感），历史列表里同一个词只占一行。
        超过 limit 时淘汰最久未查询的记录，避免无限增长。
        """
        word = (word or "").strip()
        if not word:
            return False
        c = self.conn()
        # 时间精确到微秒：同一秒内连续查多个词时，排序与裁剪才分得出先后
        # （秒级时间戳会让"谁最久没查"变得随机）。rowid 作为次级排序兜底。
        now = datetime.now().isoformat()
        row = c.execute(
            "SELECT word FROM history WHERE word=? COLLATE NOCASE", (word,)
        ).fetchone()
        if row is not None:
            c.execute(
                "UPDATE history SET queried_at=?, times=times+1 WHERE word=?",
                (now, row[0]))
        else:
            c.execute(
                "INSERT INTO history(word, queried_at, times) VALUES(?,?,1)",
                (word, now))
            if limit > 0:
                over = (c.execute(
                    "SELECT COUNT(*) FROM history").fetchone()[0] or 0) - limit
                if over > 0:
                    c.execute(
                        "DELETE FROM history WHERE rowid IN ("
                        "SELECT rowid FROM history"
                        " ORDER BY queried_at ASC, rowid ASC LIMIT ?)", (over,))
        c.commit()
        return True

    def history_recent(self, limit: int = 200, keyword: str = ""
                       ) -> List[tuple]:
        """返回 [(word, queried_at, times)]，按最近查询时间倒序。

        keyword 非空时只返回包含该片段的词（不区分大小写）。
        """
        c = self.conn()
        kw = (keyword or "").strip()
        if kw:
            rows = c.execute(
                "SELECT word, queried_at, times FROM history"
                " WHERE word LIKE ? COLLATE NOCASE"
                " ORDER BY queried_at DESC, rowid DESC LIMIT ?",
                (f"%{kw}%", max(limit, 0) or 200)
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT word, queried_at, times FROM history"
                " ORDER BY queried_at DESC, rowid DESC LIMIT ?",
                (max(limit, 0) or 200,)
            ).fetchall()
        return [(r[0], r[1] or "", r[2] or 1) for r in rows]

    def history_remove(self, word: str) -> bool:
        cur = self.conn().execute(
            "DELETE FROM history WHERE word=?", ((word or "").strip(),))
        self.conn().commit()
        return cur.rowcount > 0

    def history_clear(self):
        c = self.conn()
        c.execute("DELETE FROM history")
        c.commit()

    def history_count(self) -> int:
        return self.conn().execute(
            "SELECT COUNT(*) FROM history").fetchone()[0] or 0
