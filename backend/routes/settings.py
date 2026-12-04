"""Settings API: load/save runtime configuration + connection diagnostics.

Settings are persisted in the SQLite DB (single row, key='runtime'). The API
key is never returned in full — GET returns a masked preview and a
`has_api_key` flag; PUT accepts either a new key or None (keep existing).
"""
from __future__ import annotations

import logging
import re
from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel, Field

log = logging.getLogger("aiemployer.settings")

router = APIRouter(prefix="/api/settings", tags=["settings"])


# ---- schemas -------------------------------------------------------------------

class ProxyIn(BaseModel):
    enabled: bool = False
    protocol: Literal["http", "https", "socks5"] = "http"
    host: str = ""
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str = ""
    password: str | None = None     # None => keep stored password


class SettingsIn(BaseModel):
    """Global runtime knobs only — per-API key/base_url/model now live in
    Connections (routes/providers.py, Provider table)."""
    timeout_seconds: int = Field(default=120, ge=5, le=600)
    max_retries: int = Field(default=3, ge=0, le=10)
    proxy: ProxyIn | None = None
    user_color: str | None = None   # chat highlight color for the human user


class SettingsOut(BaseModel):
    timeout_seconds: int
    max_retries: int
    proxy: dict
    user_color: str = "#00FF9D"


# ---- helpers -------------------------------------------------------------------

async def _load_raw(db) -> dict:
    from backend.db import Setting

    async with db.session() as s:
        row = await s.get(Setting, "runtime")
        return (row.value if row else {}) or {}


async def _save_raw(db, data: dict) -> None:
    from backend.db import Setting

    async with db.session() as s:
        existing = await s.get(Setting, "runtime")
        if existing:
            existing.value = data
        else:
            s.add(Setting(key="runtime", value=data))
        await s.commit()


def _resolved(settings: dict, incoming: SettingsIn) -> dict:
    """Merge incoming form data over stored settings, honoring 'keep' semantics."""
    out = dict(settings)
    out["timeout_seconds"] = incoming.timeout_seconds
    out["max_retries"] = incoming.max_retries
    if incoming.proxy is not None:
        proxy = dict(out.get("proxy") or {})
        proxy["enabled"] = incoming.proxy.enabled
        proxy["protocol"] = incoming.proxy.protocol
        proxy["host"] = incoming.proxy.host
        if incoming.proxy.port is not None:
            proxy["port"] = incoming.proxy.port
        proxy["username"] = incoming.proxy.username
        if incoming.proxy.password is not None:
            proxy["password"] = incoming.proxy.password
        out["proxy"] = proxy
    if incoming.user_color and re.fullmatch(r"#[0-9a-fA-F]{6}", incoming.user_color.strip()):
        out["user_color"] = incoming.user_color.strip().lower()
    return out


def _to_out(settings: dict) -> SettingsOut:
    return SettingsOut(
        timeout_seconds=settings.get("timeout_seconds") or 120,
        max_retries=settings.get("max_retries") or 3,
        proxy=settings.get("proxy") or {"enabled": False},
        user_color=settings.get("user_color") or "#00FF9D",
    )


# ---- routes ----------------------------------------------------------------------

@router.get("", response_model=SettingsOut)
async def get_settings() -> SettingsOut:
    from backend.main import db

    return _to_out(await _load_raw(db))


@router.put("", response_model=SettingsOut)
async def save_settings(body: SettingsIn) -> SettingsOut:
    from backend.main import db

    merged = _resolved(await _load_raw(db), body)
    await _save_raw(db, merged)
    log.info("settings saved (timeout=%s retries=%s)", merged.get("timeout_seconds"), merged.get("max_retries"))
    return _to_out(merged)
