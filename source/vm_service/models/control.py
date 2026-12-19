from __future__ import annotations
from typing import Literal

from pydantic import BaseModel, Field


class VMSh(BaseModel):
    command: str
    timeout: int = 5


class VMShResponse(BaseModel):
    ok: bool
    reason: str = ""
    stdout: str | bytes = ""
    stderr: str | bytes = ""
    exit_code: int | None = None


class ListDirItem(BaseModel):
    path: str
    name: str
    path_type: Literal["directory", "file"]

    def __hash__(self):
        return hash((self.path,))


class ElementResponse(BaseModel):
    ok: bool
    reason: str = ""


class FileContent(BaseModel):
    name: str
    content: str
    length: int
    found: bool


class SearchRequest(BaseModel):
    pattern: str = Field(
        default=..., description="Text/regex pattern to search with grep."
    )
    root: str = Field(
        default="/app", description="Root directory where the search starts."
    )
    case_insensitive: bool = Field(default=False, description="Use -i flag in grep.")
    include_globs: list[str] = Field(
        default_factory=list, description="Patterns for --include=*.ext"
    )
    exclude_dirs: list[str] = Field(
        default_factory=lambda: [".git"],
        description="Directories to exclude with --exclude-dir=",
    )
    max_results_total: int | None = Field(
        default=None, description="Hard cap for the total number of matches."
    )
    timeout_seconds: int = Field(
        default=10, description="Timeout for the SSH channel in seconds."
    )


class SearchHit(BaseModel):
    path: str
    matchs: list[str]


class ListeningPort(BaseModel):
    port: int = Field(default=..., description="TCP port a process is listening on.")
    address: str = Field(
        default=...,
        description="Bind address (0.0.0.0/::/* or 127.0.0.1). All are reachable "
        "from the preview proxy because the direct-tcpip channel originates inside the VM.",
    )
    process: str | None = Field(
        default=None, description="Process name owning the socket, if known."
    )
    pid: int | None = Field(
        default=None, description="Process id owning the socket, if known."
    )


class VMProxyRequest(BaseModel):
    target_port: int = Field(
        default=..., description="App port inside the VM to proxy to."
    )
    method: str = Field(default="GET", description="HTTP method.")
    path: str = Field(
        default="/", description="Origin-form request target including query string."
    )
    headers: dict[str, str] = Field(
        default_factory=dict, description="Request headers to forward upstream."
    )
    body_b64: str | None = Field(
        default=None, description="Base64-encoded request body."
    )
    timeout: float = Field(default=30.0, description="Per-request timeout in seconds.")


class VMProxyResponse(BaseModel):
    ok: bool = True
    status: int = Field(
        default=502, description="Upstream HTTP status (or 502 on failure)."
    )
    reason: str = ""
    headers: list[tuple[str, str]] = Field(
        default_factory=list, description="Upstream response headers."
    )
    body_b64: str = Field(default="", description="Base64-encoded response body.")


class VMFile(BaseModel):
    path: str = Field(default="/", description="Path for the file")
    text: str | None = Field(default=None, description="UTF-8 text content")
    content_b64: str | None = Field(
        default=None, description="Base64-encoded bytes for binary files"
    )
    mode: int = Field(json_schema_extra={"example": 0o644})


class VMPath(BaseModel):
    path: str = Field(default="/", description="Paths for the files")


class VMPaths(BaseModel):
    paths: list[str] = Field(["/"], description="Paths for the files")
    depth: int = Field(default=1, description="Depth for the tree")


class VMUploadFiles(BaseModel):
    dest_path: str | None = Field(default="/app", description="Base path for the files")
    files: list[VMFile] = Field(default=..., description="List of fields to send")
    clean: bool | None = Field(default=False, description="Clean the dest path dir")


class StartProcessRequest(BaseModel):
    command: str = Field(
        default=..., description="Shell command to run detached in the VM."
    )
    cwd: str = Field(default="/app", description="Working directory for the process.")


class ProcessStatusRequest(BaseModel):
    job_id: str = Field(default=..., description="Job id returned by start-process.")
    lines: int = Field(
        default=80, description="Number of trailing log lines to return."
    )
    since_bytes: int | None = Field(
        default=None,
        description="If set, return only log bytes AFTER this offset (delta polling) "
        "instead of the trailing lines.",
    )
    wait: int = Field(
        default=0,
        description="If >0, block up to this many seconds for the job to exit before "
        "returning (server-side wait, so the caller need not poll).",
    )


class ProcessRef(BaseModel):
    job_id: str = Field(default=..., description="Job id returned by start-process.")


class StartProcessResponse(BaseModel):
    ok: bool
    job_id: str = ""
    pid: int | None = None
    log_path: str = ""
    reason: str = ""


class ProcessStatusResponse(BaseModel):
    ok: bool
    job_id: str
    status: Literal["running", "exited", "unknown"] = "unknown"
    pid: int | None = None
    log: str = ""
    log_size: int = Field(
        default=0,
        description="Current total byte size of the log (use as next since_bytes).",
    )
    reason: str = ""


class ProcessActionResponse(BaseModel):
    ok: bool
    job_id: str
    status: str = ""
    reason: str = ""
