"""Relay v4 models — one clean contract, no artificial caps.

Concepts
--------
Batch        — every submission is a batch; the batch as a whole gets one id.
Job          — one example (multi-file, shared env, steps). Expanded server-side into
               *cells* when it carries a matrix (platform × runtime × stdin_cases).
               Jobs carrying the same `env_group` are bundled server-side into ONE
               cell (shared workdir, `group_order` order) for cross-example compatibility.
Cell         — the executable unit (a row in the index). job_id = "<job_id>#<cell>".
Step         — a command sequence executed in the SAME workdir/venv, in order
               (cross-example dependency, e.g. "create file" → "read it").
Artifact     — any file produced under outputs/ — images, audio, logs, binaries.
               Stored on disk, downloaded by agents via streaming GET (no base64 bloat).
"""
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field

SCHEMA = 4

class JobStep(BaseModel):
    order: int = 0  # stable ascending; ties retain array order
    service_ready_file: Optional[str] = None  # keep process alive until cell cleanup
    observe_network: bool = False  # opt-in process-tree connect syscall counts
    name: str
    entry_point: str
    timeout: float = 60
    dependencies: List[str] = Field(default_factory=list)   # pip installs before this step

class JobMatrix(BaseModel):
    platforms: List[str] = Field(default_factory=list)      # e.g. ["linux", "windows", "macos"]
    runtimes: List[str] = Field(default_factory=list)       # e.g. ["python-3.11", "python-3.13", "node-22"]
    stdin_cases: List[str] = Field(default_factory=list)    # e.g. ["1 2\n", "3 4 5\n"]

class JobSubmission(BaseModel):
    job_id: Optional[str] = None
    platform: str                                          # base platform (used if matrix.platforms empty)
    runtime: Optional[str] = None                          # base runtime tag; omit and the relay
                                                         # infers it from file extensions
    files: Dict[str, str] = Field(default_factory=dict)    # base files {relpath: text}
    files_variants: Dict[str, Dict[str, str]] = Field(default_factory=dict)  # platform -> overlay files
    entry_point: Optional[str] = None                      # single-step compat
    steps: Optional[List[JobStep]] = None                  # preferred: shared env, sequential
    dependencies: List[str] = Field(default_factory=list)
    observe_network: bool = False
    network_required: bool = False
    stdin: Optional[str] = None
    matrix: Optional[JobMatrix] = None
    timeout: float = 60                                    # per step unless step overrides
    stop_on_failure: bool = True
    env_group: Optional[str] = None                        # 2+ jobs sharing this flag run in ONE
                                                           # sandbox workdir (cross-example compat)
    group_order: int = 0                                   # execution order inside the group (asc)

class BatchSubmission(BaseModel):
    batch_id: Optional[str] = None
    jobs: List[JobSubmission] = Field(default_factory=list)

class WorkerRegisterRequest(BaseModel):
    worker_id: int
    url: str                                # primary url: runner://<os>/<uuid> or pull:// token
    urls: Optional[List[str]] = None        # optional tunnel redundancy: tried in order
    environment: "Environment"

class Environment(BaseModel):
    platform: str
    os_version: str
    runtimes: List[str]                     # runtime tags this runner can execute
    max_concurrent_jobs: int = 4
    notes: Optional[str] = None

class ResultObject(BaseModel):
    job_id: str                             # cell id: "<base>#<cell>"
    exit_code: int
    timed_out: bool
    category: Literal["success", "timeout", "dependency_install_failed",
                      "infra_failure", "checker_error", "not_applicable"]
    install_network_report: List[Dict] = Field(default_factory=list)
    steps: List[Dict] = Field(default_factory=list)   # per-step {name,stdout,stderr,exit_code,timed_out}
    filesystem_state: Optional[Dict[str, str]] = None # relpath -> "sha256:.." | "b64:.."
    artifacts: List[Dict] = Field(default_factory=list)  # artifact refs declared by runner
    failure_reason: Optional[str] = None

WorkerRegisterRequest.model_rebuild()

# ---- internal index row (never serialized to callers) ----
class JobMeta(BaseModel):
    job_id: str                 # cell id
    base_job_id: str            # original job_id from the batch
    batch_id: str
    cell: str                   # e.g. "linux/python-3.12/case-1" or "base"
    platform: str
    runtime: str
    timeout: float
    status: str = "queued"      # queued | claimed | complete
    submitted_at: float
    retry_count: int = 0
    claimed_by: Optional[int] = None
    claimed_worker_url: Optional[str] = None
    claimed_at: Optional[float] = None
    claim_deadline: Optional[float] = None
    completed_at: Optional[float] = None
    last_abandon_reason: Optional[str] = None
    stdin_case: Optional[int] = None

# ---- artifact metadata (stored in artifacts/<id>.json; bytes in artifacts/<id>.bin) ----
class ArtifactMeta(BaseModel):
    artifact_id: str
    batch_id: str
    job_id: str                 # cell id
    path: str                   # path inside the job workdir
    kind: str                   # image | audio | file
    content_type: str
    size: int
    sha256: str
    created_at: float
