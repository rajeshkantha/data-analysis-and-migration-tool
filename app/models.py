"""Tables from design section 10."""
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Project(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    name: str
    description: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class OrgConnection(SQLModel, table=True):
    __tablename__ = "org_connection"
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    role: str  # SOURCE | TARGET
    label: str = ""
    auth_type: str = "CLIENT_CREDENTIALS"  # CLIENT_CREDENTIALS | WEB_SERVER
    # CLIENT_CREDENTIALS
    my_domain_url: str = ""
    client_id: str = ""
    enc_client_secret: str = ""
    # WEB_SERVER (client id comes from .env)
    login_host: str = ""
    enc_refresh_token: str = ""
    # NOT_CONNECTED | CONNECTED | NEEDS_REAUTH | ERROR
    auth_status: str = "NOT_CONNECTED"
    instance_url: str = ""
    org_id: str = ""
    org_name: str = ""
    is_sandbox: Optional[bool] = None
    run_as_username: str = ""
    api_version: str = ""
    last_tested_at: Optional[datetime] = None
    last_error: str = ""


class IdFieldConfig(SQLModel, table=True):
    __tablename__ = "id_field_config"
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    object_api_name: str
    kind: str  # REFERENCE_ID | EXTERNAL_ID
    source_field: str
    target_field: str
    id_length: str = "AUTO"  # AUTO | 15 | 18
    updated_at: datetime = Field(default_factory=utcnow)


class Pipeline(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", index=True)
    name: str
    description: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class PipelineStep(SQLModel, table=True):
    __tablename__ = "pipeline_step"
    id: Optional[int] = Field(default=None, primary_key=True)
    pipeline_id: int = Field(foreign_key="pipeline.id", index=True)
    seq: int = 0
    name: str = ""
    object_api_name: str = ""
    step_type: str = "RECORD"  # RECORD | FILES | ATTACHMENTS
    parent_step_id: Optional[int] = None
    parent_field: str = ""
    soql_filter: str = ""
    match_strategies: str = "[]"  # JSON list
    normalisation: str = "{}"  # JSON object
    options: str = "{}"  # JSON object


class Run(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    pipeline_id: int = Field(foreign_key="pipeline.id", index=True)
    mode: str = "ANALYSIS"
    # PENDING | RUNNING | COMPLETED | FAILED | CANCELLED
    status: str = "PENDING"
    created_at: datetime = Field(default_factory=utcnow)
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    error: str = ""
    run_db_path: str = ""
    log: str = ""


class StepResult(SQLModel, table=True):
    __tablename__ = "step_result"
    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(foreign_key="run.id", index=True)
    step_id: int
    status: str = "PENDING"  # PENDING | RUNNING | COMPLETED | FAILED
    source_count: int = 0
    target_count: int = 0
    matched: int = 0
    missing: int = 0
    parent_missing: int = 0
    dup_source: int = 0
    ambiguous_target: int = 0
    key_empty: int = 0
    extra_target: int = 0
    link_missing: int = 0
    wrong_parent: int = 0
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class FixRun(SQLModel, table=True):
    """Phase 2: fixes planned from one analysis run and applied to the target org."""

    __tablename__ = "fix_run"
    id: Optional[int] = Field(default=None, primary_key=True)
    analysis_run_id: int = Field(foreign_key="run.id", index=True)
    pipeline_id: int = Field(foreign_key="pipeline.id", index=True)
    # PLANNING | PLANNED | APPLYING | APPLIED | ROLLING_BACK | ROLLED_BACK | FAILED | CANCELLED
    status: str = "PLANNING"
    options: str = "{}"  # JSON: which fix types to plan, excluded fields, ...
    applied_types: str = "[]"  # JSON: action types chosen at apply time
    created_at: datetime = Field(default_factory=utcnow)
    planned_at: Optional[datetime] = None
    apply_started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    target_org_id: str = ""
    target_org_name: str = ""
    applied_by: str = ""  # username of the write connection
    verify_run_id: Optional[int] = None
    db_path: str = ""
    error: str = ""
    log: str = ""
