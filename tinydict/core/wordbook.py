"""生词本：基于 SQLite 的本地生词管理（分组 / 添加 / 移除 / 列表 / 判断）。

分组采用**标签式多归属**：一个生词可以同时属于多个分组。
- wordbook        ：生词本体（记录首次加入时间），
- wordbook_tags   ：生词 ↔ 分组 的关联。

视图：ALL_GROUPS(-1) 表示全部生词；正整数表示某个分组。

**不变量：每个生词必须至少属于一个分组**，没有「未分组」这种状态。
把词移出最后一个分组、清空分组之后，它会自动归入默认生词本
（DEFAULT_GROUP_ID）；只有「从默认生词本移出 / 清空默认生词本」例外，此时
视为从生词本中移除。删除单词本走另一条语义：直接删掉只属于它的词。
数据层负责兜底（database._ensure_has_group）。
"""

from typing import List, Optional, Sequence, Tuple

from .database import (
    ALL_GROUPS, BOOK_COLORS, DEFAULT_GROUP_ID, GROUP_KIND_LIBRARY,
    GROUP_KIND_VOCAB, Database, WordGroup, _LEGACY_DEFAULT_GROUP_NAME,
)
from .wordbook_io import align_group_times, normalize_added_at

__all__ = [
    "WordBook", "WordGroup",
    "ALL_GROUPS", "DEFAULT_GROUP_ID", "BOOK_COLORS",
    "GROUP_KIND_VOCAB", "GROUP_KIND_LIBRARY",
]


class WordBook:
    def __init__(self, db: Database):
        self._db = db

    # ------------------------------------------------------------------ 分组
    def groups(self) -> List[WordGroup]:
        """全部分组（含生词数），按界面顺序。"""
        return self._db.group_list()

    def group_name(self, group_id: int) -> str:
        for g in self._db.group_list():
            if g.id == group_id:
                return g.name
        return ""

    def group_kind(self, group_id: int) -> str:
        """分组属性：GROUP_KIND_VOCAB（生词本）/ GROUP_KIND_LIBRARY（词汇库）。"""
        return self._db.group_kind(group_id)

    def add_group(self, name: str, kind: str = GROUP_KIND_VOCAB,
                  color: str = "") -> Optional[WordGroup]:
        """新建分组，重名返回 None；kind 默认生词本，color 缺省自动取色。"""
        name = (name or "").strip()
        if not name:
            return None
        gid = self._db.group_add(name, kind, color)
        if gid is None:
            return None
        # 回读一次，把数据层分配的颜色/规范化后的属性带回给调用方
        return next((g for g in self._db.group_list() if g.id == gid), None)

    def set_group_kind(self, group_id: int, kind: str) -> bool:
        """切换分组属性（生词本 ↔ 词汇库）。"""
        return self._db.group_set_kind(group_id, kind)

    def is_library_group(self, group_id: int) -> bool:
        """词汇库分组：锁定，不加入也不移出单词。"""
        return self._db.group_kind(group_id) == GROUP_KIND_LIBRARY

    def is_word_in_library(self, word: str) -> bool:
        """词是否属于任一词汇库分组（受保护，不可删除或改动归属）。"""
        return self._db.is_word_in_library((word or "").strip())

    def rename_group(self, group_id: int, name: str) -> bool:
        name = (name or "").strip()
        if not name:
            return False
        return self._db.group_rename(group_id, name)

    def remove_group(self, group_id: int, with_words: bool = False) -> int:
        """删除单词本，返回受影响的生词条数。

        with_words=False：生词保留（只属于本分组的词归入默认生词本）；
        with_words=True ：只属于本分组的词直接删除，不再塞回默认生词本。
        """
        return self._db.group_remove(group_id, with_words)

    def reorder_groups(self, ordered_ids: Sequence[int]):
        self._db.group_reorder(ordered_ids)

    @staticmethod
    def default_group_id() -> int:
        return DEFAULT_GROUP_ID

    # ------------------------------------------------------------------ 生词
    def add(self, word: str, group_id: int = None,
            added_at: str = None) -> bool:
        """加入生词本并归入 group_id（默认生词本）。返回是否新加入了该分组。

        added_at 供导入备份 / CSV 时还原原收藏时间，None 表示「就是现在」。
        """
        word = (word or "").strip()
        if not word:
            return False
        return self._db.wordbook_add(word, group_id, added_at)

    def add_words(self, words: Sequence[str], group_id: int,
                  allow_library: bool = False) -> int:
        """批量把生词加入分组，返回新增的关联条数。

        默认拒绝写词汇库；导入路径显式传 ``allow_library=True``（恢复语义，
        与备份导入一致），因为「导入」正是创建 / 填充词汇库的正当入口。
        """
        return self._db.wordbook_add_words(
            words, group_id, allow_library=allow_library)

    def add_words_with_times(self, rows: Sequence[Tuple[str, str]],
                             group_id: int,
                             allow_library: bool = False) -> int:
        """批量加入分组并保留文件里记录的时间；``rows`` 是 ``(词, 时间)`` 列表。

        用于「CSV 里写了 added_at、但没写 groups」的旧文件：仍然按用户选的
        分组导入，但收藏时间不再是导入那一刻。``allow_library`` 同上，仅
        导入路径放行。
        """
        clean = [(word, normalize_added_at(stamp))
                 for word, stamp in rows]
        return self._db.wordbook_add_rows(
            clean, group_id, allow_library=allow_library)

    def remove(self, word: str) -> bool:
        """从生词本彻底删除（含全部分组关联）。"""
        return self._db.wordbook_remove((word or "").strip())

    def remove_from_group(self, word: str, group_id: int,
                          rehome: bool = True) -> bool:
        """只把生词移出该分组，生词本体保留。

        rehome=False 用于 ★ 下拉取消收藏：移出最后一个分组时彻底删除该生词，
        不再兜底归入默认生词本（详见 Database.wordbook_remove_from_group）。
        """
        return self._db.wordbook_remove_from_group(
            (word or "").strip(), group_id, rehome)

    def remove_words_from_group(self, words: Sequence[str], group_id: int) -> int:
        return self._db.wordbook_remove_words_from_group(words, group_id)

    def clear(self, group_id: int = ALL_GROUPS) -> None:
        """清空整个生词本（默认）或指定分组。"""
        self._db.wordbook_clear(group_id)

    def has(self, word: str, group_id: int = None) -> bool:
        """group_id 为空时判断是否在生词本中，否则判断是否在该分组中。"""
        return self._db.wordbook_has((word or "").strip(), group_id)

    def groups_of(self, word: str) -> List[str]:
        """该生词所属的全部分组名。"""
        return self._db.wordbook_groups_of((word or "").strip())

    def groups_of_word(self, word: str,
                       kind: str = "") -> List[WordGroup]:
        """该词所属单词本（带颜色），kind 非空时只取该属性。

        词条详情的词汇库胶囊传 GROUP_KIND_LIBRARY，只列词汇库。
        """
        return self._db.wordbook_groups_of_word((word or "").strip(), kind)

    def words(self, group_id: int = ALL_GROUPS,
              keyword: str = "", kind: str = "") -> List[Tuple[str, str]]:
        """返回 [(word, added_at)]，按加入时间倒序。

        keyword 非空时只返回包含该片段的词（不区分大小写，按字面匹配）；
        搜索范围仍是 group_id 指定的分组（ALL_GROUPS 即整个生词本）。
        kind 非空时只返回属于该属性分组的词（生词本 / 词汇库 tab 用）。
        """
        return self._db.wordbook_list(group_id, keyword, kind)

    def export_rows(
            self,
            group_id: int = ALL_GROUPS,
            group_ids: Optional[Sequence[int]] = None,
    ) -> List[Tuple[str, str, List[str], List[str]]]:
        """导出用：``[(word, added_at, [分组名…], [各分组时间…])]``。

        后两个列表一一对应，格式与 Android ``ExportRow`` 完全一致。

        ``group_ids`` 传了具体分组时按「只导出这些生词本」处理：以全部生词
        为基准，丢掉不属于任何所选分组的词，并把每行剩下的归属与时间收敛到
        所选分组。这样文件导入回任意一端都只会建出所选分组，不会把没选的
        分组一起带回来。``None`` 时完全走旧路径（逐字节兼容 Android）。
        """
        if group_ids is None:
            return self._db.wordbook_export(group_id)
        wanted_ids = set(group_ids)
        names = {g.name for g in self.groups() if g.id in wanted_ids}
        out: List[Tuple[str, str, List[str], List[str]]] = []
        for word, added, gs, times in self._db.wordbook_export(ALL_GROUPS):
            aligned = align_group_times(gs, times, added)
            pairs = [(n, t) for n, t in zip(gs, aligned) if n in names]
            if not pairs:
                continue
            out.append((word, added,
                        [n for n, _ in pairs], [t for _, t in pairs]))
        return out

    def restore(self, payload: dict) -> dict:
        """从 JSON 备份合并恢复（不覆盖、不删除现有数据）。

        payload 为 ``wordbook_io.parse_backup()`` 的结果。缺少的分组自动新建
        （顶层清单里没有词的空分组也会保留），已存在的词只补它还没有的归属，
        **每个分组各自的收藏时间**都会还原。
        """
        return self._restore(payload.get("groups") or [],
                             payload.get("words") or [],
                             payload.get("group_kinds") or {},
                             payload.get("group_colors") or {})

    def restore_rows(self, rows: Sequence[dict]) -> dict:
        """从带归属的 CSV 行合并恢复，走与 JSON 备份完全相同的还原逻辑。

        ``rows`` 为 ``wordbook_io.parse_rows()`` 的结果。CSV 是扁平表，没有
        顶层分组清单，所以从各行里按顺序收集出分组名（含空归属行的兜底）。
        """
        groups: List[str] = []
        for row in rows:
            for name in row.get("groups") or []:
                if name and name not in groups:
                    groups.append(name)
        return self._restore(groups, rows)

    def _restore(self, group_names: Sequence[str],
                 items: Sequence[dict],
                 group_kinds: dict = None,
                 group_colors: dict = None) -> dict:
        """CSV / JSON 共用的恢复实现：建分组、按名还原、按分组写时间。

        ``group_kinds`` / ``group_colors`` 来自 JSON 备份的可选字段：新建
        分组时保留词汇库属性与图标色；已存在的同名分组不改属性/颜色
        （导入只合并，不改动用户现有数据）。
        返回 {'words': 新增生词数, 'tags': 新增分组归属数, 'groups': 新建分组数}
        """
        group_kinds = group_kinds or {}
        group_colors = group_colors or {}
        groups = self.groups()
        name_to_id = {g.name: g.id for g in groups}
        # 旧备份里的「默认生词本」是现在「默认生词本」的旧名：映射到同一个本，
        # 否则恢复后会出现两个默认本，词被分散在两处。若库里真有一个用户
        # 自建的「默认生词本」（老库没迁移走），则尊重它，不做映射。
        default_name = self.group_name(DEFAULT_GROUP_ID) or "默认生词本"

        def _canon(name: str) -> str:
            if (name == _LEGACY_DEFAULT_GROUP_NAME
                    and _LEGACY_DEFAULT_GROUP_NAME not in name_to_id):
                return default_name
            return name

        new_groups = 0

        def _group_id(name: str):
            nonlocal new_groups
            name = _canon(name)
            gid = name_to_id.get(name)
            if gid is not None:
                return gid
            # 备份里标记为词汇库的，新建时就锁定；只有恢复路径能往锁定库
            # 写入词（见下面的 allow_library=True），日常操作仍一律拒绝。
            kind = (group_kinds.get(name) or group_kinds.get(_canon(name))
                    or GROUP_KIND_VOCAB)
            if kind not in (GROUP_KIND_VOCAB, GROUP_KIND_LIBRARY):
                kind = GROUP_KIND_VOCAB
            color = (group_colors.get(name) or group_colors.get(_canon(name))
                     or "")
            g = self.add_group(name, kind, color)
            if g is None:                       # 理论上不会发生（刚查过清单）
                return None
            name_to_id[name] = g.id
            new_groups += 1
            return g.id

        for name in group_names:
            if name:
                _group_id(name)

        new_words = 0
        new_tags = 0
        for item in items:
            word = (item.get("word") or "").strip()
            if not word:
                continue
            existed = self._db.wordbook_has(word)
            names = [n for n in (item.get("groups") or []) if n]
            added_at = normalize_added_at(item.get("added_at") or "")
            times = align_group_times(
                names, item.get("group_added_at") or [], added_at)
            if not names:
                # 文件里没写分组（老备份 / 手写的 CSV）：归入默认生词本，
                # 不允许出现无归属的词（数据层不变量）。
                names = [default_name]
                times = [added_at]
            seen = set()
            for i, name in enumerate(names):
                if name in seen:                # 同名分组只插一次，保留首次的时间
                    continue
                seen.add(name)
                gid = _group_id(name)
                if gid is None:
                    continue
                stamp = normalize_added_at(times[i]) or added_at
                if self._db.wordbook_add(
                        word, gid, stamp or None, allow_library=True):
                    new_tags += 1
            if not existed:
                new_words += 1
        return {"words": new_words, "tags": new_tags, "groups": new_groups}

    def stats(self) -> dict:
        """{'all': 全部生词数, 'groups': {id: 数}}。"""
        return self._db.wordbook_stats()
