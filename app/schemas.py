"""Pydantic schemas for API validation."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

Priority = Literal["low", "medium", "high", "critical"]
ProjectStatus = Literal["planning", "active", "on_hold", "completed", "archived"]
TaskStatus = Literal["todo", "in_progress", "blocked", "done"]
ItemStatus = Literal["open", "done"]
RiskStatus = Literal["open", "mitigated", "closed"]


def _clean_date(v: Any) -> Any:
    if v in ("", None):
        return None
    return v


class ProjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str = ""
    category: str = ""
    owners: list[str] = []
    status: ProjectStatus = "planning"
    priority: Priority = "medium"
    start_date: str | None = None
    due_date: str | None = None
    budget: float | None = Field(default=None, ge=0)

    _d = field_validator("start_date", "due_date")(_clean_date)


class ProjectPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = None
    category: str | None = None
    owners: list[str] | None = None
    status: ProjectStatus | None = None
    priority: Priority | None = None
    start_date: str | None = None
    due_date: str | None = None
    budget: float | None = Field(default=None, ge=0)
    memory: str | None = Field(default=None, max_length=8000)

    _d = field_validator("start_date", "due_date")(_clean_date)


class TaskIn(BaseModel):
    project_id: int
    title: str = Field(min_length=1, max_length=300)
    description: str = ""
    status: TaskStatus = "todo"
    priority: Priority = "medium"
    assignee: str = ""
    start_date: str | None = None
    due_date: str | None = None
    milestone_id: int | None = None
    progress: int = Field(default=0, ge=0, le=100)

    _d = field_validator("start_date", "due_date")(_clean_date)


class TaskPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = None
    status: TaskStatus | None = None
    priority: Priority | None = None
    assignee: str | None = None
    start_date: str | None = None
    due_date: str | None = None
    milestone_id: int | None = None
    progress: int | None = Field(default=None, ge=0, le=100)

    _d = field_validator("start_date", "due_date")(_clean_date)


class MilestoneIn(BaseModel):
    project_id: int
    title: str = Field(min_length=1, max_length=200)
    due_date: str | None = None
    status: ItemStatus = "open"
    _d = field_validator("due_date")(_clean_date)


class ObjectiveIn(BaseModel):
    project_id: int
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    target_date: str | None = None
    status: ItemStatus = "open"
    _d = field_validator("target_date")(_clean_date)


class RiskIn(BaseModel):
    project_id: int
    title: str = Field(min_length=1, max_length=200)
    likelihood: int = Field(default=3, ge=1, le=5)
    impact: int = Field(default=3, ge=1, le=5)
    mitigation: str = ""
    status: RiskStatus = "open"


class DependencyIn(BaseModel):
    task_id: int
    depends_on_task_id: int


class BoardIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    project_id: int | None = None


class NodeIn(BaseModel):
    id: str = ""
    board_id: int = 0
    type: str
    x: float = 0
    y: float = 0
    width: float = 240
    height: float = 140
    data: dict[str, Any] = {}
    z: int = 0


class EdgeIn(BaseModel):
    id: str = ""
    board_id: int = 0
    source: str
    target: str
    label: str = ""
    data: dict[str, Any] = {}


class BoardSync(BaseModel):
    """Full board replacement used by undo/redo and AI canvas operations."""

    nodes: list[NodeIn]
    edges: list[EdgeIn]


class NoteIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    content: str = ""
    kind: Literal["note", "idea", "link", "doc"] = "note"
    project_id: int | None = None
    url: str = ""
    tags: list[str] = []


class NotePatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    content: str | None = None
    kind: Literal["note", "idea", "link", "doc"] | None = None
    project_id: int | None = None
    url: str | None = None
    tags: list[str] | None = None


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    project_id: int | None = None


class SettingsIn(BaseModel):
    ollama_url: str | None = None
    model: str | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    num_ctx: int | None = Field(default=None, ge=512, le=131072)
    monitoring_enabled: bool | None = None
    embed_model: str | None = None


class AutomationIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    trigger_type: Literal["condition", "schedule"] = "condition"
    config: dict[str, Any] = {}
    action_type: Literal["notify", "create_task"] = "notify"
    action_config: dict[str, Any] = {}
    enabled: bool = True


class AutomationPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    trigger_type: Literal["condition", "schedule"] | None = None
    config: dict[str, Any] | None = None
    action_type: Literal["notify", "create_task"] | None = None
    action_config: dict[str, Any] | None = None
    enabled: bool | None = None


# --- Sprint 3: local workspace ---
class DirectoryIn(BaseModel):
    path: str = Field(min_length=1, max_length=1000)
    label: str = Field(default="", max_length=120)
    enabled: bool = True


class DirectoryPatch(BaseModel):
    label: str | None = Field(default=None, max_length=120)
    enabled: bool | None = None


class ImportLocalIn(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=100)
    analyze: bool = True


class IgnoreIn(BaseModel):
    ignored: bool = True


class LocalCanvasPlanIn(BaseModel):
    kind: Literal["architecture", "modules", "dependencies", "roadmap", "implementation", "features", "flowchart"]
    board_id: int | None = None
