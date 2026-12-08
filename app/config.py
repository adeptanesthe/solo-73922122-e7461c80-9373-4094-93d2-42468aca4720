"""机房维保值班演练 —— 应用配置。"""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    dsn: str = os.getenv(
        "PG_DSN",
        "host=127.0.0.1 port=55432 user=postgres dbname=postgres",
    )
    # 0 = 第一次执行就生成服务端预备语句（放大演练效果，贴近已预热生产会话）
    prepare_threshold: int = int(os.getenv("PREPARE_THRESHOLD", "0"))
    # 可选：打开后把 libpq 协议报文（Parse/Bind/Execute/Error）落到该目录
    trace_dir: str | None = os.getenv("PG_TRACE_DIR") or None
    schema_path: str = os.getenv("SCHEMA_PATH", "app/schema.sql")


settings = Settings()
