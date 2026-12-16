"""评测沿用原导入路径，与运行时共享同一套结果集归一化逻辑。"""

from app.domain.result_hash import hash_rows, normalize_rows

__all__ = ["normalize_rows", "hash_rows"]
