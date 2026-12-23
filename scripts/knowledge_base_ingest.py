#!/usr/bin/env python3
"""
knowledge_base_ingest.py — Production ingestion pipeline for Batho artifacts.

Loads a repo_artifact.batho file, extracts all structural graph data (entities,
relationships, file tracking, run metadata), and uploads to a knowledge base:

  1. Graph DB     — Structural code graph (nodes + edges) via REST
  2. Vector DB    — Semantic entity embeddings via NVIDIA NIM / compatible API
  3. Object Store — Raw artifact blob via MinIO / S3

Pipeline stages:
  [LOAD]      Unpack artifact ZIP → .batho/artifact/  (batho.orchestrator.load)
  [EXTRACT]   Read Arrow IPC tables via BathoBundleReader
  [TRANSFORM] Normalize to KB-ready payloads
  [UPLOAD]    Batched upsert to Graph DB + Vector DB + Object Store

Usage:
    uv run python scripts/knowledge_base_ingest.py \\
        --artifact ./artifact_batho-v1-1-0.batho \\
        --repo-root . \\
        --config ./scripts/kb_config.yaml

    # Dry run (extract + validate, no uploads):
    uv run python scripts/knowledge_base_ingest.py \\
        --artifact ./artifact_batho-v1-1-0.batho --dry-run

    # Skip individual backends:
    uv run python scripts/knowledge_base_ingest.py \\
        --artifact ./artifact_batho-v1-1-0.batho --skip-vector --skip-object-store

External dependencies:
    pip install httpx pyyaml       # REST clients (Graph DB + Vector DB)
    pip install boto3              # Object Store / MinIO — optional
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

LOGGER = logging.getLogger("kb_ingest")


# =============================================================================
# Configuration
# =============================================================================


@dataclass
class BathoConfig:
    force_reload: bool = False


@dataclass
class GraphDBConfig:
    enabled: bool = True
    endpoint: str = "http://localhost:6363"
    api_key: str = ""
    database: str = "knowledge_base"
    batch_size: int = 500
    max_retries: int = 3
    timeout_seconds: int = 30


@dataclass
class VectorDBConfig:
    enabled: bool = True
    endpoint: str = "http://localhost:8080"
    api_key: str = ""
    collection: str = "code_entities"
    embedding_endpoint: str = "http://localhost:8001/v1/embeddings"
    embedding_model: str = "nvidia/nv-embedqa-e5-v5"
    embedding_dim: int = 1024
    batch_size: int = 100
    max_retries: int = 3
    timeout_seconds: int = 60


@dataclass
class ObjectStoreConfig:
    enabled: bool = True
    endpoint: str = "http://localhost:9000"
    access_key: str = ""
    secret_key: str = ""
    bucket: str = "batho-artifacts"
    prefix: str = "repos/"
    secure: bool = False


@dataclass
class IngestConfig:
    dry_run: bool = False
    include_storage_view: bool = False
    repo_label: str = ""


@dataclass
class KBIngestConfig:
    batho: BathoConfig = field(default_factory=BathoConfig)
    graph_db: GraphDBConfig = field(default_factory=GraphDBConfig)
    vector_db: VectorDBConfig = field(default_factory=VectorDBConfig)
    object_store: ObjectStoreConfig = field(default_factory=ObjectStoreConfig)
    ingest: IngestConfig = field(default_factory=IngestConfig)

    @classmethod
    def from_yaml(cls, path: Path) -> "KBIngestConfig":
        import yaml

        with open(path) as fh:
            raw = yaml.safe_load(fh) or {}

        cfg = cls()

        if b := raw.get("batho"):
            cfg.batho = BathoConfig(
                force_reload=b.get("force_reload", cfg.batho.force_reload),
            )

        if g := raw.get("graph_db"):
            cfg.graph_db = GraphDBConfig(
                enabled=g.get("enabled", True),
                endpoint=g.get("endpoint", cfg.graph_db.endpoint),
                api_key=os.environ.get("GRAPH_DB_API_KEY", g.get("api_key", "")),
                database=g.get("database", cfg.graph_db.database),
                batch_size=g.get("batch_size", cfg.graph_db.batch_size),
                max_retries=g.get("max_retries", cfg.graph_db.max_retries),
                timeout_seconds=g.get("timeout_seconds", cfg.graph_db.timeout_seconds),
            )

        if v := raw.get("vector_db"):
            cfg.vector_db = VectorDBConfig(
                enabled=v.get("enabled", True),
                endpoint=v.get("endpoint", cfg.vector_db.endpoint),
                api_key=os.environ.get("VECTOR_DB_API_KEY", v.get("api_key", "")),
                collection=v.get("collection", cfg.vector_db.collection),
                embedding_endpoint=v.get(
                    "embedding_endpoint", cfg.vector_db.embedding_endpoint
                ),
                embedding_model=v.get("embedding_model", cfg.vector_db.embedding_model),
                embedding_dim=v.get("embedding_dim", cfg.vector_db.embedding_dim),
                batch_size=v.get("batch_size", cfg.vector_db.batch_size),
                max_retries=v.get("max_retries", cfg.vector_db.max_retries),
                timeout_seconds=v.get("timeout_seconds", cfg.vector_db.timeout_seconds),
            )

        if o := raw.get("object_store"):
            cfg.object_store = ObjectStoreConfig(
                enabled=o.get("enabled", True),
                endpoint=o.get("endpoint", cfg.object_store.endpoint),
                access_key=os.environ.get("MINIO_ACCESS_KEY", o.get("access_key", "")),
                secret_key=os.environ.get("MINIO_SECRET_KEY", o.get("secret_key", "")),
                bucket=o.get("bucket", cfg.object_store.bucket),
                prefix=o.get("prefix", cfg.object_store.prefix),
                secure=o.get("secure", False),
            )

        if i := raw.get("ingest"):
            cfg.ingest = IngestConfig(
                dry_run=i.get("dry_run", False),
                include_storage_view=i.get("include_storage_view", False),
                repo_label=i.get("repo_label", ""),
            )

        return cfg


# =============================================================================
# Extracted data models
# =============================================================================


@dataclass
class ExtractedEntity:
    entity_id: str
    file_id: int
    file_path: str
    name: str
    entity_type: str
    start_line: int
    end_line: int | None
    signature: str | None
    fqn: str | None
    is_exported: bool
    content_hash: str | None
    raw_content: str | None = None


@dataclass
class ExtractedRelationship:
    source_id: str
    target_id: str
    relation_type: str
    metadata: dict[str, Any]
    file_id: int


@dataclass
class ExtractedFile:
    file_id: int
    file_path: str
    content_hash: str
    size: int
    is_indexed: bool
    encoding: str | None
    updated_at: str


@dataclass
class ExtractedRun:
    run_uuid: str
    git_commit: str | None
    git_branch: str | None
    root_path: str
    entity_count: int
    rel_count: int
    file_count: int
    started_at: str
    completed_at: str | None
    context_overview: dict[str, Any] | None = None
    structural_metrics: dict[str, Any] | None = None


@dataclass
class BathoExtractedData:
    run: ExtractedRun
    entities: list[ExtractedEntity]
    relationships: list[ExtractedRelationship]
    files: list[ExtractedFile]
    repo_label: str
    artifact_path: Path


# =============================================================================
# Stage 1 — LOAD
# =============================================================================


class BathoLoader:
    """Unpacks a .batho artifact ZIP using Batho's own orchestrator."""

    def __init__(
        self, artifact_path: Path, repo_root: Path, force: bool = False
    ) -> None:
        self.artifact_path = artifact_path.resolve()
        self.repo_root = repo_root.resolve()
        self.force = force

    def load(self) -> Path:
        """Unpack → .batho/artifact/. Returns bundle_dir."""
        from batho.orchestrator.load import LoadOptions, run_load
        from batho.modules.storage.arrow_bundle import resolve_bundle_dir

        LOGGER.info("[LOAD] Unpacking %s → %s", self.artifact_path.name, self.repo_root)

        result = run_load(
            LoadOptions(
                root=self.repo_root,
                artifact_path=self.artifact_path,
                force=self.force,
                rebuild_bsg=True,
            )
        )
        if not result.success:
            raise RuntimeError(f"batho load failed: {result.message}")

        bundle_dir = resolve_bundle_dir(self.repo_root)
        LOGGER.info(
            "[LOAD] ✓ generation=%d, tables=%d → %s",
            result.generation,
            result.tables_loaded,
            bundle_dir,
        )
        return bundle_dir


# =============================================================================
# Stage 2 — EXTRACT
# =============================================================================


class BathoExtractor:
    """
    Reads all Arrow IPC tables from the loaded bundle.

    Tables consumed via BathoBundleReader:
      file_tracking  → ExtractedFile list
      agent_views    → ExtractedEntity list  (O(1) per-file_id slice)
      rels_views     → ExtractedRelationship list
      storage_views  → raw_content per entity  (opt-in, large)
      runs           → ExtractedRun
      run_artifacts  → context_overview + structural_metrics JSON blobs
    """

    def __init__(
        self,
        bundle_dir: Path,
        repo_root: Path,
        repo_label: str = "",
        include_storage: bool = False,
    ) -> None:
        self.bundle_dir = bundle_dir
        self.repo_root = repo_root
        self.include_storage = include_storage
        self.repo_label = repo_label or repo_root.name

    def extract(self, artifact_path: Path) -> BathoExtractedData:
        from batho.modules.storage.arrow_bundle.reader import BathoBundleReader
        from batho.modules.storage.arrow_bundle.manager import BathoBundleManager

        reader = BathoBundleReader(self.bundle_dir)
        manifest = BathoBundleManager(self.bundle_dir).load_manifest()
        run_uuid: str = manifest.get("last_run_uuid") or "loaded"

        LOGGER.info("[EXTRACT] Bundle generation=%d", manifest.get("generation", 0))

        # Run row
        all_runs = reader.get_all_runs()
        run_row = next(
            (r for r in all_runs if r.get("run_uuid") == run_uuid),
            all_runs[-1] if all_runs else None,
        )

        # Run artifacts (optional telemetry blobs)
        context_overview: dict[str, Any] | None = None
        structural_metrics: dict[str, Any] | None = None
        if run_row:
            art = reader.get_run_artifacts(run_row["run_uuid"])
            if art:
                raw_ctx = art.get("context_overview_json")
                if raw_ctx:
                    try:
                        context_overview = json.loads(raw_ctx)
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        LOGGER.debug(
                            "[EXTRACT] context_overview_json parse failed: %s", exc
                        )
                raw_str = art.get("structural_json")
                if raw_str:
                    try:
                        structural_metrics = json.loads(raw_str)
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        LOGGER.debug(
                            "[EXTRACT] structural_json parse failed: %s", exc
                        )

        extracted_run = ExtractedRun(
            run_uuid=run_uuid,
            git_commit=(run_row or {}).get("git_commit"),
            git_branch=(run_row or {}).get("git_branch"),
            root_path=str(self.repo_root),
            entity_count=int((run_row or {}).get("entity_count", 0)),
            rel_count=int((run_row or {}).get("rel_count", 0)),
            file_count=int((run_row or {}).get("file_count", 0)),
            started_at=(run_row or {}).get("started_at", ""),
            completed_at=(run_row or {}).get("completed_at"),
            context_overview=context_overview,
            structural_metrics=structural_metrics,
        )

        # File tracking
        file_tracking = reader.get_all_file_tracking()
        extracted_files: list[ExtractedFile] = []
        file_id_map: dict[str, int] = {}

        for file_path, row in file_tracking.items():
            fid = int(row.get("file_id", 0))
            file_id_map[file_path] = fid
            extracted_files.append(
                ExtractedFile(
                    file_id=fid,
                    file_path=file_path,
                    content_hash=row.get("content_hash", ""),
                    size=int(row.get("size", 0)),
                    is_indexed=bool(row.get("is_indexed", False)),
                    encoding=row.get("encoding"),
                    updated_at=row.get("updated_at", ""),
                )
            )

        LOGGER.info("[EXTRACT] Files tracked: %d", len(extracted_files))

        # Entities + relationships (per-file O(1) reads)
        extracted_entities: list[ExtractedEntity] = []
        extracted_rels: list[ExtractedRelationship] = []

        for file_path, fid in file_id_map.items():
            fa = reader.get_file_artifacts_by_id(
                fid, include_storage=self.include_storage
            )

            storage_map: dict[str, Any] = {}
            if self.include_storage:
                for sv in fa.get("storage_view", []):
                    eid = sv.get("entity_id", "")
                    if eid:
                        storage_map[eid] = sv

            for row in fa.get("agent_view", []):
                eid = row.get("entity_id") or ""
                if not eid:
                    continue
                sv = storage_map.get(eid, {})
                extracted_entities.append(
                    ExtractedEntity(
                        entity_id=eid,
                        file_id=fid,
                        file_path=file_path,
                        name=row.get("name") or "",
                        entity_type=row.get("entity_type") or "",
                        start_line=int(row.get("start_line") or 0),
                        end_line=row.get("end_line"),
                        signature=row.get("signature"),
                        fqn=row.get("fqn"),
                        is_exported=bool(row.get("is_exported", False)),
                        content_hash=row.get("content_hash"),
                        raw_content=sv.get("raw_content") if self.include_storage else None,
                    )
                )

            for row in fa.get("rels_view", []):
                src = row.get("source_id") or ""
                tgt = row.get("target_id") or ""
                rtype = row.get("relation_type") or ""
                if not src or not tgt or not rtype:
                    continue
                meta: dict[str, Any] = {}
                try:
                    raw_meta = row.get("metadata_json")
                    if raw_meta:
                        meta = json.loads(raw_meta)
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    LOGGER.debug(
                        "[EXTRACT] relationship metadata_json parse failed "
                        "(file=%s): %s",
                        file_path,
                        exc,
                    )
                extracted_rels.append(
                    ExtractedRelationship(
                        source_id=src,
                        target_id=tgt,
                        relation_type=rtype,
                        metadata=meta,
                        file_id=fid,
                    )
                )

        LOGGER.info(
            "[EXTRACT] ✓ Entities=%d, Relationships=%d",
            len(extracted_entities),
            len(extracted_rels),
        )
        return BathoExtractedData(
            run=extracted_run,
            entities=extracted_entities,
            relationships=extracted_rels,
            files=extracted_files,
            repo_label=self.repo_label,
            artifact_path=artifact_path,
        )


# =============================================================================
# Shared helpers
# =============================================================================


def _retry(fn: Any, max_retries: int, label: str) -> Any:
    """Exponential backoff retry for HTTP calls."""
    for attempt in range(max_retries):
        try:
            return fn()
        except Exception as exc:
            if attempt == max_retries - 1:
                raise
            wait = 2**attempt
            LOGGER.warning(
                "[RETRY] %s attempt %d/%d — %s — retrying in %ds",
                label,
                attempt + 1,
                max_retries,
                exc,
                wait,
            )
            time.sleep(wait)


def _chunked(lst: list, n: int) -> Iterator[list]:
    for i in range(0, len(lst), n):
        yield lst[i : i + n]


def _banner(msg: str) -> None:
    line = "=" * 60
    LOGGER.info(line)
    LOGGER.info(msg)
    LOGGER.info(line)


# =============================================================================
# Stage 4a — Graph DB Client
# =============================================================================


class GraphDBClient:
    """
    REST client for the graph.upsert_node / graph.upsert_edge interface.

    Endpoint contract expected:
      POST /admin/database            — ensure DB exists
      POST /{db}/nodes/batch          — {"nodes": [{id, labels, properties}]}
      POST /{db}/edges/batch          — {"edges": [{source_id, target_id, type, properties}]}

    Compatible with: TerminusDB Graph Gateway, custom LangGraph REST adapters.
    """

    def __init__(self, cfg: GraphDBConfig) -> None:
        self.cfg = cfg
        self._client: Any = None

    def _http(self) -> Any:
        if self._client is None:
            import httpx

            headers = {"Content-Type": "application/json"}
            if self.cfg.api_key:
                headers["Authorization"] = f"Bearer {self.cfg.api_key}"
            self._client = httpx.Client(
                base_url=self.cfg.endpoint,
                headers=headers,
                timeout=self.cfg.timeout_seconds,
            )
        return self._client

    def ensure_graph(self, repo_label: str) -> None:
        _retry(
            lambda: self._http().post(
                "/admin/database",
                json={"name": self.cfg.database, "repo_label": repo_label},
            ),
            self.cfg.max_retries,
            "ensure_graph",
        )

    def upsert_nodes_batch(self, nodes: list[dict[str, Any]]) -> None:
        resp = _retry(
            lambda: self._http().post(
                f"/{self.cfg.database}/nodes/batch",
                json={"nodes": nodes},
            ),
            self.cfg.max_retries,
            "upsert_nodes_batch",
        )
        resp.raise_for_status()

    def upsert_edges_batch(self, edges: list[dict[str, Any]]) -> None:
        resp = _retry(
            lambda: self._http().post(
                f"/{self.cfg.database}/edges/batch",
                json={"edges": edges},
            ),
            self.cfg.max_retries,
            "upsert_edges_batch",
        )
        resp.raise_for_status()

    def close(self) -> None:
        if self._client:
            self._client.close()
            self._client = None


# =============================================================================
# Stage 4b — Vector DB Client  (NVIDIA NIM compatible)
# =============================================================================


class VectorDBClient:
    """
    NVIDIA NIM-compatible embedding + vector store client.

    Embedding (OpenAI-compatible endpoint):
      POST {embedding_endpoint}
        body: {"model": ..., "input": [...], "input_type": "query", "encoding_format": "float"}

    Vector store:
      POST /collections               — create collection
      POST /collections/{name}/upsert — upsert [{id, vector, metadata}]
    """

    def __init__(self, cfg: VectorDBConfig) -> None:
        self.cfg = cfg
        self._embed_client: Any = None
        self._store_client: Any = None

    def _embed_http(self) -> Any:
        if self._embed_client is None:
            import httpx

            headers = {"Content-Type": "application/json"}
            if self.cfg.api_key:
                headers["Authorization"] = f"Bearer {self.cfg.api_key}"
            self._embed_client = httpx.Client(
                headers=headers, timeout=self.cfg.timeout_seconds
            )
        return self._embed_client

    def _store_http(self) -> Any:
        if self._store_client is None:
            import httpx

            headers = {"Content-Type": "application/json"}
            if self.cfg.api_key:
                headers["Authorization"] = f"Bearer {self.cfg.api_key}"
            self._store_client = httpx.Client(
                base_url=self.cfg.endpoint,
                headers=headers,
                timeout=self.cfg.timeout_seconds,
            )
        return self._store_client

    def ensure_collection(self) -> None:
        _retry(
            lambda: self._store_http().post(
                "/collections",
                json={
                    "name": self.cfg.collection,
                    "dimension": self.cfg.embedding_dim,
                    "metric_type": "COSINE",
                },
            ),
            self.cfg.max_retries,
            "ensure_collection",
        )

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        resp = _retry(
            lambda: self._embed_http().post(
                self.cfg.embedding_endpoint,
                json={
                    "model": self.cfg.embedding_model,
                    "input": texts,
                    "input_type": "query",
                    "encoding_format": "float",
                    "truncate": "END",
                },
            ),
            self.cfg.max_retries,
            "embed_texts",
        )
        resp.raise_for_status()
        return [item["embedding"] for item in resp.json()["data"]]

    def upsert_vectors_batch(
        self,
        ids: list[str],
        vectors: list[list[float]],
        metadata: list[dict[str, Any]],
    ) -> None:
        resp = _retry(
            lambda: self._store_http().post(
                f"/collections/{self.cfg.collection}/upsert",
                json={
                    "data": [
                        {"id": vid, "vector": vec, "metadata": meta}
                        for vid, vec, meta in zip(ids, vectors, metadata)
                    ]
                },
            ),
            self.cfg.max_retries,
            "upsert_vectors_batch",
        )
        resp.raise_for_status()

    def close(self) -> None:
        for c in (self._embed_client, self._store_client):
            if c:
                c.close()
        self._embed_client = None
        self._store_client = None


# =============================================================================
# Stage 4c — Object Store Client (MinIO / S3)
# =============================================================================


class ObjectStoreClient:
    """MinIO/S3 client — uploads the raw .batho artifact + ingest manifest."""

    def __init__(self, cfg: ObjectStoreConfig) -> None:
        self.cfg = cfg
        self._s3: Any = None

    def _boto(self) -> Any:
        if self._s3 is None:
            try:
                import boto3
                from botocore.config import Config
            except ImportError:
                raise RuntimeError(
                    "boto3 is required for object store. Run: pip install boto3"
                )
            endpoint = self.cfg.endpoint.rstrip("/")
            if not endpoint.startswith("http"):
                proto = "https" if self.cfg.secure else "http"
                endpoint = f"{proto}://{endpoint}"
            self._s3 = boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=self.cfg.access_key,
                aws_secret_access_key=self.cfg.secret_key,
                config=Config(signature_version="s3v4"),
            )
        return self._s3

    def ensure_bucket(self) -> None:
        s3 = self._boto()
        try:
            s3.head_bucket(Bucket=self.cfg.bucket)
        except Exception:
            s3.create_bucket(Bucket=self.cfg.bucket)
            LOGGER.info("[OBJECT_STORE] Created bucket: %s", self.cfg.bucket)

    def upload_artifact(
        self, artifact_path: Path, repo_label: str, run_uuid: str
    ) -> str:
        key = (
            f"{self.cfg.prefix.rstrip('/')}/{repo_label}/{run_uuid}/{artifact_path.name}"
        )
        LOGGER.info("[OBJECT_STORE] s3://%s/%s", self.cfg.bucket, key)
        self._boto().upload_file(
            str(artifact_path),
            self.cfg.bucket,
            key,
            ExtraArgs={
                "Metadata": {
                    "repo_label": repo_label,
                    "run_uuid": run_uuid,
                    "artifact_name": artifact_path.name,
                }
            },
        )
        return key

    def upload_manifest(
        self, manifest: dict[str, Any], repo_label: str, run_uuid: str
    ) -> str:
        key = f"{self.cfg.prefix.rstrip('/')}/{repo_label}/{run_uuid}/ingest_manifest.json"
        self._boto().put_object(
            Bucket=self.cfg.bucket,
            Key=key,
            Body=json.dumps(manifest, indent=2).encode("utf-8"),
            ContentType="application/json",
        )
        return key


# =============================================================================
# Transform functions
# =============================================================================


def _to_graph_node(entity: ExtractedEntity, repo_label: str) -> dict[str, Any]:
    return {
        "id": entity.entity_id,
        "labels": [entity.entity_type, "CodeEntity"],
        "properties": {
            "name": entity.name,
            "entity_type": entity.entity_type,
            "file_path": entity.file_path,
            "start_line": entity.start_line,
            "end_line": entity.end_line,
            "signature": entity.signature,
            "fqn": entity.fqn,
            "is_exported": entity.is_exported,
            "content_hash": entity.content_hash,
            "repo_label": repo_label,
        },
    }


def _to_graph_edge(rel: ExtractedRelationship, repo_label: str) -> dict[str, Any]:
    return {
        "source_id": rel.source_id,
        "target_id": rel.target_id,
        "type": rel.relation_type,
        "properties": {**rel.metadata, "repo_label": repo_label},
    }


def _to_embed_text(entity: ExtractedEntity) -> str:
    parts = [f"{entity.entity_type}: {entity.name}"]
    if entity.fqn:
        parts.append(f"FQN: {entity.fqn}")
    if entity.signature:
        parts.append(f"Signature: {entity.signature}")
    parts.append(f"File: {entity.file_path}:{entity.start_line}")
    return " | ".join(parts)


def _to_vector_metadata(entity: ExtractedEntity, repo_label: str) -> dict[str, Any]:
    return {
        "entity_id": entity.entity_id,
        "name": entity.name,
        "entity_type": entity.entity_type,
        "file_path": entity.file_path,
        "start_line": entity.start_line,
        "fqn": entity.fqn or "",
        "is_exported": entity.is_exported,
        "repo_label": repo_label,
    }


# =============================================================================
# Ingest stats
# =============================================================================


@dataclass
class IngestStats:
    nodes_upserted: int = 0
    edges_upserted: int = 0
    vectors_upserted: int = 0
    artifact_key: str = ""
    manifest_key: str = ""
    errors: list[str] = field(default_factory=list)
    duration_seconds: float = 0.0


# =============================================================================
# Pipeline Orchestrator
# =============================================================================


class KnowledgeBaseIngestor:
    """
    Full 4-stage pipeline:
      [LOAD] → [EXTRACT] → [TRANSFORM] → [UPLOAD: Graph + Vector + ObjectStore]
    """

    def __init__(self, cfg: KBIngestConfig) -> None:
        self.cfg = cfg

    def run(self, artifact_path: Path, repo_root: Path) -> IngestStats:
        t0 = time.monotonic()
        stats = IngestStats()
        repo_label = self.cfg.ingest.repo_label or repo_root.name

        _banner(f"KB Ingest  {artifact_path.name}  [{repo_label}]")

        # Stage 1: LOAD
        bundle_dir = BathoLoader(
            artifact_path=artifact_path,
            repo_root=repo_root,
            force=self.cfg.batho.force_reload,
        ).load()

        # Stage 2: EXTRACT
        data = BathoExtractor(
            bundle_dir=bundle_dir,
            repo_root=repo_root,
            repo_label=repo_label,
            include_storage=self.cfg.ingest.include_storage_view,
        ).extract(artifact_path)

        if self.cfg.ingest.dry_run:
            LOGGER.info(
                "[DRY RUN] entities=%d, rels=%d, files=%d — no uploads performed.",
                len(data.entities),
                len(data.relationships),
                len(data.files),
            )
            stats.duration_seconds = time.monotonic() - t0
            return stats

        # Stage 3+4: UPLOAD
        if self.cfg.graph_db.enabled:
            stats.nodes_upserted, stats.edges_upserted = self._graph_upload(
                data, stats
            )

        if self.cfg.vector_db.enabled:
            stats.vectors_upserted = self._vector_upload(data, stats)

        if self.cfg.object_store.enabled:
            stats.artifact_key, stats.manifest_key = self._object_upload(data, stats)

        stats.duration_seconds = time.monotonic() - t0

        _banner(
            f"Done in {stats.duration_seconds:.1f}s  "
            f"nodes={stats.nodes_upserted} edges={stats.edges_upserted} "
            f"vectors={stats.vectors_upserted}"
        )
        return stats

    # ── Graph DB upload ───────────────────────────────────────────────────────

    def _graph_upload(
        self, data: BathoExtractedData, stats: IngestStats
    ) -> tuple[int, int]:
        cfg = self.cfg.graph_db
        client = GraphDBClient(cfg)
        try:
            try:
                client.ensure_graph(data.repo_label)
            except Exception as exc:
                LOGGER.warning("[GRAPH_DB] ensure_graph: %s", exc)

            nodes_done = 0
            for i, chunk in enumerate(_chunked(data.entities, cfg.batch_size)):
                try:
                    client.upsert_nodes_batch(
                        [_to_graph_node(e, data.repo_label) for e in chunk]
                    )
                    nodes_done += len(chunk)
                    if (i + 1) % 10 == 0:
                        LOGGER.info(
                            "[GRAPH_DB] nodes %d/%d", nodes_done, len(data.entities)
                        )
                except Exception as exc:
                    LOGGER.error("[GRAPH_DB] node batch %d: %s", i, exc)
                    stats.errors.append(f"graph node batch {i}: {exc}")

            edges_done = 0
            for i, chunk in enumerate(_chunked(data.relationships, cfg.batch_size)):
                try:
                    client.upsert_edges_batch(
                        [_to_graph_edge(r, data.repo_label) for r in chunk]
                    )
                    edges_done += len(chunk)
                    if (i + 1) % 10 == 0:
                        LOGGER.info(
                            "[GRAPH_DB] edges %d/%d",
                            edges_done,
                            len(data.relationships),
                        )
                except Exception as exc:
                    LOGGER.error("[GRAPH_DB] edge batch %d: %s", i, exc)
                    stats.errors.append(f"graph edge batch {i}: {exc}")

            LOGGER.info("[GRAPH_DB] ✓ nodes=%d edges=%d", nodes_done, edges_done)
            return nodes_done, edges_done
        finally:
            client.close()

    # ── Vector DB upload ──────────────────────────────────────────────────────

    def _vector_upload(self, data: BathoExtractedData, stats: IngestStats) -> int:
        cfg = self.cfg.vector_db
        client = VectorDBClient(cfg)

        # Skip SYNTAX_GLUE — these are whitespace/punctuation filler nodes
        embeddable = [
            e for e in data.entities
            if e.entity_type not in ("SYNTAX_GLUE",) and e.name
        ]
        LOGGER.info(
            "[VECTOR_DB] Embedding %d/%d entities (batch=%d)",
            len(embeddable),
            len(data.entities),
            cfg.batch_size,
        )

        try:
            try:
                client.ensure_collection()
            except Exception as exc:
                LOGGER.warning("[VECTOR_DB] ensure_collection: %s", exc)

            done = 0
            for i, chunk in enumerate(_chunked(embeddable, cfg.batch_size)):
                try:
                    vectors = client.embed_texts([_to_embed_text(e) for e in chunk])
                    client.upsert_vectors_batch(
                        ids=[e.entity_id for e in chunk],
                        vectors=vectors,
                        metadata=[
                            _to_vector_metadata(e, data.repo_label) for e in chunk
                        ],
                    )
                    done += len(chunk)
                    LOGGER.info("[VECTOR_DB] vectors %d/%d", done, len(embeddable))
                except Exception as exc:
                    LOGGER.error("[VECTOR_DB] batch %d failed: %s", i, exc)
                    stats.errors.append(f"vector batch {i}: {exc}")

            LOGGER.info("[VECTOR_DB] ✓ vectors=%d", done)
            return done
        finally:
            client.close()

    # ── Object Store upload ───────────────────────────────────────────────────

    def _object_upload(
        self, data: BathoExtractedData, stats: IngestStats
    ) -> tuple[str, str]:
        client = ObjectStoreClient(self.cfg.object_store)
        artifact_key = ""
        manifest_key = ""

        try:
            client.ensure_bucket()
        except Exception as exc:
            LOGGER.warning("[OBJECT_STORE] ensure_bucket: %s", exc)

        try:
            artifact_key = client.upload_artifact(
                data.artifact_path, data.repo_label, data.run.run_uuid
            )
            LOGGER.info("[OBJECT_STORE] ✓ artifact → %s", artifact_key)
        except Exception as exc:
            LOGGER.error("[OBJECT_STORE] artifact upload failed: %s", exc)
            stats.errors.append(f"object artifact upload: {exc}")

        try:
            manifest_key = client.upload_manifest(
                {
                    "repo_label": data.repo_label,
                    "run_uuid": data.run.run_uuid,
                    "git_commit": data.run.git_commit,
                    "git_branch": data.run.git_branch,
                    "root_path": data.run.root_path,
                    "ingested_at": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime()
                    ),
                    "entity_count": len(data.entities),
                    "relationship_count": len(data.relationships),
                    "file_count": len(data.files),
                    "nodes_upserted": stats.nodes_upserted,
                    "edges_upserted": stats.edges_upserted,
                    "vectors_upserted": stats.vectors_upserted,
                    "artifact_key": artifact_key,
                },
                data.repo_label,
                data.run.run_uuid,
            )
            LOGGER.info("[OBJECT_STORE] ✓ manifest → %s", manifest_key)
        except Exception as exc:
            LOGGER.error("[OBJECT_STORE] manifest upload failed: %s", exc)
            stats.errors.append(f"object manifest upload: {exc}")

        return artifact_key, manifest_key


# =============================================================================
# CLI
# =============================================================================


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="knowledge_base_ingest",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--artifact",
        type=Path,
        required=True,
        help="Path to repo_artifact.batho / artifact_<name>.batho",
    )
    p.add_argument(
        "--repo-root",
        type=Path,
        default=Path("."),
        help="Repository root directory (default: .)",
    )
    p.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to kb_config.yaml",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Extract only — no uploads",
    )
    p.add_argument(
        "--force",
        action="store_true",
        help="Force re-unpack of existing bundle",
    )
    p.add_argument(
        "--skip-graph",
        action="store_true",
        help="Skip Graph DB uploads",
    )
    p.add_argument(
        "--skip-vector",
        action="store_true",
        help="Skip Vector DB uploads",
    )
    p.add_argument(
        "--skip-object-store",
        action="store_true",
        help="Skip Object Store uploads",
    )
    p.add_argument(
        "--repo-label",
        type=str,
        default="",
        help="Override repo label (default: repo_root dirname)",
    )
    p.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)-8s %(message)s",
        datefmt="%H:%M:%S",
    )

    # Load config
    config_path = args.config
    if config_path is None:
        for candidate in (
            Path("scripts/kb_config.yaml"),
            Path("kb_config.yaml"),
        ):
            if candidate.exists():
                config_path = candidate
                break

    if config_path and config_path.exists():
        LOGGER.info("Config: %s", config_path)
        cfg = KBIngestConfig.from_yaml(config_path)
    else:
        LOGGER.info("No kb_config.yaml found — using defaults + env vars")
        cfg = KBIngestConfig()

    # CLI overrides
    if args.dry_run:
        cfg.ingest.dry_run = True
    if args.force:
        cfg.batho.force_reload = True
    if args.skip_graph:
        cfg.graph_db.enabled = False
    if args.skip_vector:
        cfg.vector_db.enabled = False
    if args.skip_object_store:
        cfg.object_store.enabled = False
    if args.repo_label:
        cfg.ingest.repo_label = args.repo_label

    # Validate inputs
    artifact_path = args.artifact.resolve()
    if not artifact_path.exists():
        LOGGER.error("Artifact not found: %s", artifact_path)
        return 1

    repo_root = args.repo_root.resolve()
    if not repo_root.is_dir():
        LOGGER.error("Repo root is not a directory: %s", repo_root)
        return 1

    # Run pipeline
    try:
        stats = KnowledgeBaseIngestor(cfg).run(
            artifact_path=artifact_path, repo_root=repo_root
        )
        return 2 if stats.errors else 0
    except Exception as exc:
        LOGGER.exception("Pipeline failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
