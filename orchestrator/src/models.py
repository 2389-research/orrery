from urllib.parse import urlparse

from typing import Literal
from pydantic import BaseModel, Field, field_validator
from datetime import datetime

class DocumentSummary(BaseModel):
    id: str
    title: str
    status: str
    created_at: datetime
    domains: list[str] = []
    entity_count: int = 0

class DocumentDetail(BaseModel):
    id: str
    title: str
    source_path: str | None
    content: str
    metadata: dict | None
    status: str
    created_at: datetime
    domains: list[dict] = []
    entities: list[dict] = []

class DomainInfo(BaseModel):
    id: str
    path: str
    parent_path: str | None
    document_count: int
    spec_version: int | None
    children: list["DomainInfo"] = []

class EntitySummary(BaseModel):
    id: str
    canonical_name: str
    type: str
    source_count: int = 0
    domains: list[str] = []

class EntityDetail(BaseModel):
    id: str
    canonical_name: str
    type: str
    created_at: datetime
    sources: list[dict] = []
    merge_history: list[str] = []

class JobInfo(BaseModel):
    id: str
    type: str
    target: str
    status: str
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None

class Stats(BaseModel):
    document_count: int
    entity_count: int
    domain_count: int
    active_jobs: int
    image_count: int = 0

class IngestResult(BaseModel):
    document_id: str
    title: str
    domains: list[str]
    entity_count: int
    jobs_queued: list[str]
    content_type: str = "text"

class DirectoryIngestRequest(BaseModel):
    path: str


class TextIngestRequest(BaseModel):
    """Ingest a document from raw text (no file upload) — the JSON entry point used by
    programmatic callers and the MCP `ingest_text` tool. The text IS the source, so no
    raw artifact is stored (source_path is None)."""
    title: str
    content: str


class RepoIngestRequest(BaseModel):
    """A git checkout to summarize into a collection of code_intent documents.

    `path` is a server-side directory, not an upload: the repo is read where it sits
    and only the SUMMARIES are stored (the graph is a map over the code, not a copy
    of it). `name` becomes the collection's name and its unique `path` key.
    """
    path: str
    name: str
    provenance_kind: str | None = None  # override; falls back to the flow default for
                                         # a git_repo collection if absent/invalid


class PdfIngestRequest(BaseModel):
    """A server-side PDF to ingest as an ordered chain of page-documents."""
    path: str
    name: str
    vision_mode: str = "always"          # always | fallback | off
    provenance_kind: str | None = None


class TrackerRunsIngestRequest(BaseModel):
    """A corpus of tracker code-gen runs. One run becomes one collection.

    `path` is either a directory of pre-made per-run summary JSONs (recognised by an
    `index.json`, needing no model calls at all) or a raw corpus the worker summarizes
    itself. `chain` states the trajectory order explicitly; without it the worker falls
    back to the ground-truth rung order. `runs_dir` is where the raw artifacts are
    staged so `documents.source_path` resolves in-container.
    """
    path: str
    chain: list[str] | None = None
    runs_dir: str | None = None


class CcvaultIngestRequest(BaseModel):
    """A staged ccvault session archive to ingest into the ACTIVE (target) noosphere.

    `path` is a server-side location holding ccvault's output — a `ccvault.db` file or a
    directory containing one (staged the way repos stage under /data/repos). Ingestion is
    incremental and idempotent per workspace via the ccvault_* ledgers, so re-pointing at
    the same archive only picks up new sessions / unseen query_ids.

    IMPORTANT: target a CLONE of the source noosphere (see docs/ccvault-ingestion.md) so
    the [entity:…] ids in sessions resolve — never a formal/full noosphere. `label` names
    the single persistent ccvault collection in this workspace (get-or-create).
    """
    path: str
    label: str = "ccvault"
    provenance_kind: str | None = None  # override; defaults to agent_report for a ccvault silo


def _http_url(v: str) -> str:
    """The worker fetches server_url with urllib, which also opens file:/ftp: — allow http(s) only."""
    if urlparse(v).scheme.lower() not in ("http", "https"):
        raise ValueError("server_url must be an http or https URL")
    return v


class HortonIngestRequest(BaseModel):
    """Ingest Horton office-mic transcripts; collections are derived per chunk by the worker."""
    server_url: str = "http://localhost:8080"
    spec_id: str | None = None

    @field_validator("server_url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        return _http_url(v)


class EnrichStretchesRequest(BaseModel):
    """Enqueue transcript stretch enrichment, optionally scoped by collection / time window."""
    collection: str | None = None
    since: str | None = None
    until: str | None = None
    limit: int | None = Field(default=None, ge=1)
    force: bool | None = None  # bypass content_hash skip; re-enrich all in-scope stretches


class MeridianIngestRequest(BaseModel):
    """Ingest Claude Code sessions from a meridian server into a noosphere (workspace)."""
    server_url: str = "http://localhost:8080"
    name: str = "Code Sessions"
    # "segment" = fixed ~3k-char runs (default); "task" = one unit per human-prompted task
    # (experiment), linked subagents folded into their parent.
    segmentation: Literal["segment", "task"] = "segment"

    @field_validator("server_url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        return _http_url(v)


class ImportDocument(BaseModel):
    """One document of a POST /collections/import. `key` is its identity within the
    collection (source_path = <collection path>/<key>), so re-importing a key updates it in
    place. `parent` names another key in the same import."""
    key: str = Field(min_length=1, pattern=r"^[^/]+$")
    title: str = Field(min_length=1)
    content: str = Field(min_length=1)
    role: str = Field(default="leaf", pattern=r"^(root|group|leaf)$")
    parent: str | None = None
    # Default follows repo collections: leaves emit co-occurrence, summaries above them don't.
    emits_cooccurrence: bool | None = None
    content_type: str = "text"
    metadata: dict | None = None


class CollectionImportRequest(BaseModel):
    """A structured collection built by a flow outside Orrery (#137). No model work happens
    in the route; the worker upserts each document and runs the normal classify/extract
    pipeline on it. Consumers separate imported documents from others with slices
    (?collection= / ?silo= / ?kind=), not by skipping extraction."""
    name: str = Field(min_length=1)
    kind: str = Field(min_length=1)       # collection TYPE, e.g. "docsum"
    path: str = Field(min_length=1)       # unique collection key, e.g. "docsum://<workspace>"
    replace: bool = False                 # soft-delete members missing from this import
    provenance_kind: str | None = None    # silo provenance override (see pipeline/silo.py)
    domain_path: str | None = Field(default=None, min_length=1)  # set to skip per-doc classification
    documents: list[ImportDocument] = Field(min_length=1)

    @field_validator("kind")
    @classmethod
    def _check_kind(cls, v: str) -> str:
        # Built-in flows own their kinds. Reusing one would let an import pass the
        # same-kind check in the route and write into (or `replace` away) a repo's,
        # meridian's, etc. collection.
        from .pipeline.silo import FLOW_DEFAULT_KIND
        if v in FLOW_DEFAULT_KIND:
            raise ValueError(f"kind {v!r} is reserved for a built-in ingest flow")
        return v

    @field_validator("provenance_kind")
    @classmethod
    def _check_provenance(cls, v: str | None) -> str | None:
        from .pipeline.silo import KINDS
        if v is not None and v not in KINDS:
            raise ValueError(f"provenance_kind must be one of {sorted(KINDS)}")
        return v

    @field_validator("path")
    @classmethod
    def _norm_path(cls, v: str) -> str:
        # The worker keys documents at <path>/<key>; 'x' and 'x/' must be one collection.
        v = v.rstrip("/")
        if not v:
            raise ValueError("path must not be empty")
        return v

    @field_validator("documents")
    @classmethod
    def _check_tree(cls, docs: list[ImportDocument]) -> list[ImportDocument]:
        seen_keys: set[str] = set()
        dup = {d.key for d in docs if d.key in seen_keys or seen_keys.add(d.key)}
        if dup:
            raise ValueError(f"duplicate document keys: {sorted(dup)}")
        parent = {d.key: d.parent for d in docs}
        for d in docs:
            if d.parent is not None and d.parent not in parent:
                raise ValueError(f"document {d.key!r} has unknown parent {d.parent!r}")
        acyclic: set[str] = set()   # keys whose chain is known to reach a root: O(n) overall
        for start in parent:
            path, on_path, k = [], set(), start
            while k is not None and k not in acyclic:
                if k in on_path:
                    raise ValueError(f"parent cycle through {k!r}")
                on_path.add(k)
                path.append(k)
                k = parent[k]
            acyclic.update(path)
        return docs


class RoleModel(BaseModel):
    """Where one kind of model work runs for a workspace: a target name and an optional model."""
    target: str
    model: str | None = None


class SetModelsRequest(BaseModel):
    """Per-workspace model targets. `model_target` covers all three roles; a role's own entry
    overrides it. Omitted top-level fields are left as they are. A supplied role object replaces
    that role's setting: its `model` omitted or null clears the role's model, and a `target` of
    "" clears the role's override so it inherits `model_target` again. `model_target: ""`
    clears the shorthand. `fallback_target` (optional `fallback_model`) is where a call goes when
    the chosen target fails or returns nothing; "" clears it (and its model). `fallback_model`
    applies to every role (default: each role's model on the fallback target)."""
    model_target: str | None = None
    fallback_target: str | None = None
    fallback_model: str | None = None
    summarization: RoleModel | None = None
    classification: RoleModel | None = None
    extraction: RoleModel | None = None


class SetSummarizationRequest(BaseModel):
    """Per-workspace summarization override. `model` null/omitted clears it."""
    target: str
    model: str | None = None
