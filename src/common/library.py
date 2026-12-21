"""common/library.py ——逻辑知识库标识契约（跨域唯一来源）。

存储层（PG 知识文档/向量过滤）与知识域（配置、登记表、检索）都需要同一套
`library_id` 合法性规则；放在 common 避免 storage → knowledge 的反向依赖。
仍是单用户系统，没有多用户 ACL：库标识不区分"谁"能读写，只是逻辑检索范围与
配置键；另外 library_id 还承载一个按库的 AI 访问授权
开关（`state/library_access.json`，由 `src.knowledge.access` 管理）：未授权的
库，主对话模型读不到其中的资料，这是本系统唯一的"按库"访问边界，与多用户
权限模型无关。
"""

from __future__ import annotations

DEFAULT_LIBRARY_ID = "default"
DEFAULT_LIBRARY_NAME = "默认知识库"

# 内置日记库：资料面（/knowledge/files 列表、上传、删除）对它只读——条目由
# 日记页写原文后经索引器落库，不能从资料面增删（见 .agent/docs/notes/design/knowledge-api.md）。
DIARY_LIBRARY_ID = "diary"
READONLY_LIBRARY_IDS = frozenset({DIARY_LIBRARY_ID})

# 内置图库（A9）：类型 image，只收图片条目（条目 = knowledge_documents 的
# modality='image' 行 + knowledge_gallery_items 侧表）。文本资料不能落到图库，
# 图库条目也不能当普通资料上传——两侧都由「库类型」闸拦截
# （见 .agent/docs/notes/design/knowledge-gallery.md）。
GALLERY_LIBRARY_ID = "gallery"
GALLERY_LIBRARY_NAME = "图库"
IMAGE_ONLY_LIBRARY_IDS = frozenset({GALLERY_LIBRARY_ID})

# 内置库（不可删除、类型不可改；名称/说明可改）。
BUILTIN_LIBRARY_IDS = frozenset({DEFAULT_LIBRARY_ID, DIARY_LIBRARY_ID, GALLERY_LIBRARY_ID})



def normalize_library_id(value) -> str:
    """库标识归一：None/空白 → 默认库；其余去首尾空白原样返回。"""
    if value is None:
        return DEFAULT_LIBRARY_ID
    text = str(value).strip()
    return text or DEFAULT_LIBRARY_ID


def valid_library_id(value) -> bool:
    """库标识合法性：非空字符串、不含路径分隔符、不含 `..`。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text or text != value:
        return False
    if "/" in text or "\\" in text or ".." in text:
        return False
    return True
