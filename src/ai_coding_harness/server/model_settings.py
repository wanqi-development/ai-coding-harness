"""Load live model configuration from durable state."""

from __future__ import annotations

import logging
from typing import Any

from ai_coding_harness.config import (
    DEFAULT_PROVIDER_PROTOCOL,
    PROVIDER_SEED_PATH,
    ModelConfig,
    Settings,
    load_provider_seed,
    model_metas_of,
    provider_key_for,
    provider_metas_of,
)
from ai_coding_harness.db import Database, dao

logger = logging.getLogger(__name__)


async def apply_model_endpoints(settings: Settings, database: Database) -> None:
    """把库里「按智能体」的模型连接读进 Settings。

    读库失败只告警、照常用 `.env` 那套起 —— 配置表坏了不该让整个平台起不来。

    **先清空再落**：只增不清的话，「恢复默认」（删掉库里那一行）在内存里会留下幽灵
    （旧连接照旧生效），而且新写入的那几行也看不出来。所以这里是一份完整刷新。

    ``intent_mode`` 那一行只记「意图识别走 JEV 还是大模型」；其余行按 ``user_id``
    装进各自的 ``user_agent_models``，绝不跨用户回落。``user_id`` 为空的行只保留给
    无用户的老测试夹具。

    **什么时候调**：启动时一次；界面上保存/恢复默认之后**再调一次** —— 主智能体每轮现建
    （``session/manager.py::get_agent``），所以下一轮就用新连接了，不用重启后端（2026-10-14）。
    正在跑的那一轮仍用它自己那份 agent（这一轮不会中途换模型）。
    """
    from ai_coding_harness.db import dao  # 局部 import：装配期用一次，不必进模块头

    try:
        async with database.session() as db:
            rows = await dao.list_model_endpoints(db)
    except Exception:
        logger.exception("读模型连接表失败，本次启动只用 .env 里的模型配置")
        return
    try:
        async with database.session() as db:
            provider_rows = await dao.list_model_providers(db)
    except Exception:
        logger.warning("读提供商协议失败，模型行退回按 base_url 推导 provider", exc_info=True)
        provider_rows = []
    # 读成功才清空：读库失败时保留上一份（清空等于把上一份配置也弄没了）
    settings.agent_models = {}
    settings.user_agent_models = {}
    settings.user_intent_modes = {}
    settings.intent_mode = "jev"
    settings.typesafe_api_key = ""
    settings.typesafe_base_url = ""
    settings.typesafe_model_name = "jev-latest"
    provider_metas = (
        provider_metas_of(provider_rows)
        if provider_rows
        else settings.provider_metas()
    )

    def runtime_model(row: Any, *, model_override: str | None = None) -> ModelConfig:
        stored_provider = str(getattr(row, "provider", "") or "").strip()
        provider = stored_provider or provider_key_for(row.base_url or "", provider_metas)
        meta = next(
            (candidate for candidate in provider_metas if candidate.provider == provider),
            None,
        )
        return ModelConfig(
            model=model_override if model_override is not None else (row.model_name or ""),
            api_key=row.api_key or "",
            base_url=row.base_url or "",
            provider=provider or "custom",
            protocol=meta.protocol if meta is not None else DEFAULT_PROVIDER_PROTOCOL,
            context_window=int(row.context_window or 0),
        )
    for row in rows:
        user_id = getattr(row, "user_id", None)
        if user_id is None:
            if row.agent == "intent_mode":
                mode = (row.model_name or "").strip().lower()
                if mode in ("jev", "llm"):
                    settings.intent_mode = mode
                continue
            if row.agent == "jev":
                settings.typesafe_api_key = row.api_key or ""
                settings.typesafe_base_url = row.base_url or ""
                settings.typesafe_model_name = (row.model_name or "").strip() or "jev-latest"
                continue
            if not (row.model_name or "").strip():
                continue
            settings.agent_models[row.agent] = runtime_model(row)
            continue
        if row.agent == "intent_mode":
            mode = (row.model_name or "").strip().lower()
            if mode in ("jev", "llm"):
                settings.user_intent_modes[int(user_id)] = mode
            continue
        if row.agent != "jev" and not (row.model_name or "").strip():
            continue
        settings.user_agent_models.setdefault(int(user_id), {})[row.agent] = (
            runtime_model(
                row,
                model_override=(row.model_name or "").strip()
                or ("jev-latest" if row.agent == "jev" else ""),
            )
        )
    logger.info(
        "模型连接已从库里加载：%d 个用户各自一份配置",
        len(settings.user_agent_models),
    )


async def apply_model_providers(settings: Settings, database: Database) -> None:
    """把库里「提供商目录」读进 Settings（**启动时一次**）。

    **表为空才灌种子**（``config/model_providers.toml``）：之后以库为准 —— 用户在库里的改动不该
    被下次启动覆盖回去；要重新对齐种子文件走 ``POST /model-config/providers/reload``。
    读库失败 / 种子也读不到都只告警：界面退回内置那份 ``PROVIDER_OPTIONS``，行为与以前一致。
    """
    from ai_coding_harness.db import dao  # 局部 import：装配期用一次，不必进模块头

    try:
        async with database.session() as db:
            if await dao.count_model_providers(db) == 0:
                seed = load_provider_seed()
                if seed:
                    count = await dao.seed_model_providers(db, seed)
                    logger.info("提供商目录为空，已按 %s 灌入 %d 家", PROVIDER_SEED_PATH, count)
                else:
                    logger.warning(
                        "提供商目录为空，种子文件也读不到（%s）——界面用内置那份", PROVIDER_SEED_PATH
                    )
            rows = await dao.list_model_providers(db)
    except Exception:
        logger.exception("读提供商目录失败，界面用内置那份")
        return
    settings.providers = provider_metas_of(rows)
    logger.info(
        "提供商目录已从库里加载：%d 家（启用 %d）",
        len(settings.providers),
        len(settings.provider_metas()),
    )


async def reload_model_providers(settings: Settings, database: Database) -> int:
    """按种子文件**对齐**目录：同名行整行覆盖、新家插入，表里多出来的行不动。返回对齐了几行。

    这是「改了 ``config/model_providers.toml`` 想让它生效」的唯一入口：启动时只在新库（表为空）灌，
    免得把用户在库里的改动手动改回去。
    """
    from ai_coding_harness.db import dao

    seed = load_provider_seed()
    if not seed:
        raise FileNotFoundError(f"种子文件读不到或为空：{PROVIDER_SEED_PATH}")
    async with database.session() as db:
        await dao.seed_model_providers(db, seed)
        rows = await dao.list_model_providers(db)
    settings.providers = provider_metas_of(rows)
    return len(seed)


async def apply_provider_models(settings: Settings, database: Database) -> None:
    """把「供应商的模型详情」读进 Settings（启动时一次；界面刷新之后也会当场刷）。

    窗口按模型查就查这一份（``Settings.window_for_model``）——它是**内存镜像**，因为
    ``resolve_window`` 是同步函数（中间件与服务都在同步路径上用它）。
    读库失败只告警：查不到窗口就退回家那格与兜底值，不该让平台起不来。
    """
    from ai_coding_harness.db import dao  # 局部 import：装配期用一次，不必进模块头

    try:
        async with database.session() as db:
            rows = await dao.list_provider_models(db)
    except Exception:
        logger.exception("读供应商模型详情失败，本次启动不用它查窗口")
        return
    settings.provider_models = model_metas_of(rows)
    logger.info(
        "供应商模型详情已从库里加载：%d 条（%d 家）",
        len(settings.provider_models),
        len({item.provider for item in settings.provider_models}),
    )
