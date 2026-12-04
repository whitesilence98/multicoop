"""Projects: named, switchable folders that agent tool calls run against.

CRUD under /api/projects. Exactly one project is "active" at a time (same
single-flag pattern as Provider.is_default in routes/providers.py); agents'
read_file/write_file/list_dir/terminal calls are confined to whichever
folder is active (backend/main.py's _active_workspace()).
"""
from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy import update as sa_update

log = logging.getLogger("aiemployer.projects")

router = APIRouter(prefix="/api/projects", tags=["projects"])


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    path: str = Field(min_length=1, max_length=500)


class ProjectOut(BaseModel):
    id: int
    name: str
    path: str
    is_active: bool


def _p_dict(p) -> dict:
    return {"id": p.id, "name": p.name, "path": p.path, "is_active": bool(p.is_active)}


@router.get("", response_model=list[ProjectOut])
async def list_projects() -> list[ProjectOut]:
    from backend.main import db
    from backend.db import Project

    async with db.session() as s:
        rows = (await s.execute(select(Project).order_by(Project.id))).scalars().all()
    return [ProjectOut(**_p_dict(p)) for p in rows]


@router.post("", response_model=ProjectOut, status_code=201)
async def create_project(body: ProjectIn) -> ProjectOut:
    from backend.main import db
    from backend.db import Project

    folder = Path(body.path).expanduser()
    if not folder.is_dir():
        raise HTTPException(400, f"not a directory: {body.path}")

    async with db.session() as s:
        p = Project(name=body.name.strip(), path=str(folder.resolve()))
        s.add(p)
        await s.commit()
        return ProjectOut(**_p_dict(p))


@router.patch("/{project_id}/activate", response_model=ProjectOut)
async def activate_project(project_id: int) -> ProjectOut:
    from backend.main import db
    from backend.db import Project

    async with db.session() as s:
        p = await s.get(Project, project_id)
        if not p:
            raise HTTPException(404, "project not found")
        await s.execute(sa_update(Project).values(is_active=False))
        p.is_active = True
        await s.commit()
        return ProjectOut(**_p_dict(p))


@router.delete("/{project_id}")
async def delete_project(project_id: int) -> dict[str, str]:
    from backend.main import db
    from backend.db import Project

    async with db.session() as s:
        p = await s.get(Project, project_id)
        if not p:
            raise HTTPException(404, "project not found")
        if p.is_active:
            raise HTTPException(409, "cannot delete the active project \u2014 activate another one first")
        total = (await s.execute(select(Project))).scalars().all()
        if len(total) <= 1:
            raise HTTPException(409, "cannot delete the last remaining project")
        await s.delete(p)
        await s.commit()
    return {"status": "deleted"}


def seed_default(db, workspace: Path) -> None:
    """One-time seed: the existing sandbox folder becomes the first, active
    project so nothing breaks for people who never add one."""
    import asyncio

    from backend.db import Project

    async def _go() -> None:
        async with db.session() as s:
            existing = (await s.execute(select(Project))).scalars().all()
            if existing:
                return
            s.add(Project(name="default workspace", path=str(workspace.resolve()), is_active=True))
            await s.commit()
            log.info("seeded default project at %s", workspace)

    try:
        asyncio.get_running_loop().create_task(_go())
    except RuntimeError:
        asyncio.run(_go())
