"""应用配置：所有环境变量经 pydantic-settings 统一管理。

设计要点：
1. 代码里禁止出现 os.getenv —— 配置只有一个入口（本模块），便于审计与测试覆盖；
2. 管理连接（PG_ADMIN_DSN）与只读连接（PG_RO_DSN）分离：
   灌数据/建评测集用管理员身份，Agent 执行 SQL 永远只用只读角色；
3. LLM_* 走 OpenAI 兼容协议，DeepSeek/Qwen/本地 vLLM 一套客户端，改 BASE_URL 即切换。
"""
from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # ---- 应用 ----
    app_env: str = "dev"
    log_level: str = "INFO"

    # ---- PostgreSQL ----
    pg_admin_dsn: str = Field(
        default="postgresql://postgres:postgres@localhost:5432/ecommerce"
    )
    pg_ro_dsn: str = Field(
        default="postgresql://datacrew_ro:datacrew_ro_pwd@localhost:5432/ecommerce"
    )
    pg_pool_min: int = 5
    pg_pool_max: int = 20
    # checkpointer 池大小（DC-8 压测暴露的独立瓶颈：一次 invoke 约 11 次
    # checkpoint 写入，10 条连接会把并发请求串成队列）。默认 30 的依据：
    # PG max_connections=100，业务池 20+20 + checkpointer 30 = 70，留 30 余量；
    # 实测并发 100/200 档 QPS 22.7→30.0、27.3→37.8（README §11）。
    checkpointer_pool_max: int = 30

    # ---- Redis ----
    redis_url: str = "redis://localhost:6379/0"

    # ---- Ask Worker ----
    ask_worker_embedded: bool = True
    ask_worker_concurrency: int = Field(default=8, ge=1)
    ask_event_stream_ttl_s: int = Field(default=1800, ge=1)
    ask_event_stream_maxlen: int = Field(default=200, ge=1)
    ask_worker_heartbeat_s: float = Field(default=5.0, gt=0)
    ask_worker_stale_s: float = Field(default=30.0, gt=0)
    ask_sse_ping_s: float = Field(default=10.0, gt=0)

    # ---- 对象存储（适配器模式：local / minio 可切换）----
    # local：本地磁盘（当前网络环境 MinIO 镜像不可达时的默认选择）
    # minio：网络恢复后在 .env 改此值即可，业务代码零改动
    storage_backend: str = "local"
    storage_local_root: str = "data/storage"
    minio_endpoint: str = "localhost:9000"
    minio_access_key: str = "minioadmin"
    minio_secret_key: str = "minioadmin"
    minio_bucket: str = "datacrew"
    minio_secure: bool = False

    # ---- LLM（OpenAI 兼容）----
    llm_provider: str = "deepseek"
    llm_api_key: str = ""
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-chat"        # 主力：SQL 生成、结论解读
    llm_small_model: str = "deepseek-chat"  # 轻任务：意图分类、歧义检测（可换更便宜模型）
    llm_temperature: float = 0.0
    llm_max_concurrency: int = 8
    llm_timeout_s: float = 60.0
    # mock：规则假模型，无 API Key 跑通全链路（CI 默认）；real：真实 LLM
    llm_mode: str = "mock"

    # ---- 安全 ----
    dev_demo_api_key_enabled: bool = False
    auth_jwt_secret: SecretStr = SecretStr("")
    tenant_reader_dsns: dict[str, SecretStr] = Field(default_factory=dict)
    rate_limit_per_min: int = 20            # 每身份每分钟请求数（token bucket）
    sql_row_limit: int = 1000               # SQL 结果行数硬上限
    sql_timeout_ms: int = 3000              # 语句超时

    # ---- 记忆 ----
    # 短期对话记忆：Redis 主读，PG 摘要兜底；默认关闭，灰度开启。
    # 它只存 focus/最近结果摘要，不替代 checkpointer（PG 任务状态）。
    dialogue_memory_enabled: bool = False
    dialogue_memory_ttl_s: int = 1800          # Redis 滑动 TTL 30 分钟
    dialogue_memory_max_turns: int = 5         # 只保留最近 5 轮摘要
    dialogue_memory_pg_fallback: bool = True   # Redis miss 时回查 mem.dialogue_summaries

    # ---- 可观测（Langfuse，留空则降级为本地日志）----
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "https://cloud.langfuse.com"

    @property
    def langfuse_enabled(self) -> bool:
        return bool(self.langfuse_public_key and self.langfuse_secret_key)


@lru_cache
def get_settings() -> Settings:
    """进程内单例。测试中可用 get_settings.cache_clear() 重置。"""
    return Settings()
