"""diary ——内置日记知识库（用户原文层）。

日记是用户知识库的第一个内置库：按日划分的 Markdown 原文（data/diary/YYYY-MM-DD.md），
日期即文档身份，内容 sha256 即版本。本包只负责用户原文的读写/日历/导入与阅读状态派生，
不回写 AI 记忆或灵魂（Spec 2.1 四层分离）。派生索引与夜间提炼由各自管道消费本层原文。
"""

from src.diary.service import DIARY_LIBRARY_ID, DiaryService

__all__ = ["DIARY_LIBRARY_ID", "DiaryService"]