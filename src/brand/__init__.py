"""聊天头像、品牌名与独立名称记录持久化领域。"""

from src.brand.names import (
    DEFAULT_AI_NAME,
    DEFAULT_USER_NAME,
    NameValidationError,
    Names,
    NamesRevisionConflict,
    NamesUnavailable,
    ensure_names_record,
    read_names,
    validate_name,
    write_names,
)
from src.brand.store import (
    AVATAR_ROLES,
    BRAND_FILENAME,
    MAX_AVATAR_BYTES,
    BrandStore,
    BrandValidationError,
)

__all__ = [
    "AVATAR_ROLES",
    "BRAND_FILENAME",
    "MAX_AVATAR_BYTES",
    "BrandStore",
    "BrandValidationError",
    "DEFAULT_AI_NAME",
    "DEFAULT_USER_NAME",
    "Names",
    "NameValidationError",
    "NamesRevisionConflict",
    "NamesUnavailable",
    "ensure_names_record",
    "read_names",
    "validate_name",
    "write_names",
]
