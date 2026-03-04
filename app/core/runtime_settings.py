"""Admin-editable runtime configuration.

AppSetting rows and FeatureFlag rows are the source of truth; a short Redis
cache keeps hot-path reads (relay loop, matchmaker tick) cheap. Admin writes
invalidate the cache so changes apply within seconds without a deploy.
"""

import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cache_delete, cache_get_json, cache_set_json
from app.db.models import AppSetting, FeatureFlag
from app.db.seed import DEFAULT_SETTINGS, FEATURE_FLAGS

log = logging.getLogger(__name__)

_SETTINGS_KEY = "cfg:settings"
_FLAGS_KEY = "cfg:flags"
_TTL = 30


async def all_settings(session: AsyncSession) -> dict[str, Any]:
    cached = await cache_get_json(_SETTINGS_KEY)
    if cached is not None:
        return cached
    rows = (await session.execute(select(AppSetting))).scalars().all()
    data = {row.key: row.value for row in rows}
    # Fill gaps with code defaults so a missing row never breaks a feature.
    for key, (value, _desc) in DEFAULT_SETTINGS.items():
        data.setdefault(key, value)
    await cache_set_json(_SETTINGS_KEY, data, ttl=_TTL)
    return data


async def get_setting(session: AsyncSession, key: str, default: Any = None) -> Any:
    data = await all_settings(session)
    if key in data:
        return data[key]
    if key in DEFAULT_SETTINGS:
        return DEFAULT_SETTINGS[key][0]
    return default


async def set_setting(session: AsyncSession, key: str, value: Any, description: str = "") -> None:
    row = await session.get(AppSetting, key)
    if row:
        row.value = value
        if description:
            row.description = description
    else:
        session.add(AppSetting(key=key, value=value, description=description))
    await session.flush()
    await cache_delete(_SETTINGS_KEY)


async def all_flags(session: AsyncSession) -> dict[str, bool]:
    cached = await cache_get_json(_FLAGS_KEY)
    if cached is not None:
        return cached
    rows = (await session.execute(select(FeatureFlag))).scalars().all()
    data = {row.key: row.enabled for row in rows}
    for key in FEATURE_FLAGS:
        data.setdefault(key, True)
    await cache_set_json(_FLAGS_KEY, data, ttl=_TTL)
    return data


async def flag_enabled(session: AsyncSession, key: str) -> bool:
    return (await all_flags(session)).get(key, True)


async def set_flag(session: AsyncSession, key: str, enabled: bool) -> None:
    row = await session.get(FeatureFlag, key)
    if row:
        row.enabled = enabled
    else:
        session.add(FeatureFlag(key=key, enabled=enabled, description=FEATURE_FLAGS.get(key, "")))
    await session.flush()
    await cache_delete(_FLAGS_KEY)
