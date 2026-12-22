"""VLA-MCP - FastMCP 3.2 bridge for Vision-Language-Action stacks."""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastmcp import Context, FastMCP
from pydantic import Field

from . import __version__
from .config import get_config
from .engine.dataset_store import DatasetStore
from .engine.dmuon_runner import DMuonRunner
from .engine.event_segmenter import EventSegmenter
from .engine.fleet_bridge import FleetBridge
from .engine.hf_weights import HFWeightManager
from .engine.pipeline_runner import PipelineRunner
from .engine.wall_runner import WallRunner
from .engine.world_model_runner import WorldModelRunner
from .engine.xvla_adapter import XVLAAdapter
from .errors import _error_response, _wrap
from .pipeline_liveness import check_pipeline_liveness
from .prompts_resources import register_prompts_and_resources
from .tools.diary import register_diary_tool
from .tools.prefab import register_prefab_tools
from .web import setup_webapp

if os.name == "nt":
    try:
        import msvcrt

        msvcrt.setmode(sys.stdin.fileno(), os.O_BINARY)
        msvcrt.setmode(sys.stdout.fileno(), os.O_BINARY)
    except (ImportError, OSError, AttributeError):
        pass

structlog.configure(
    processors=[
        structlog.stdlib.filter_by_level,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
    wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

logger = structlog.get_logger(__name__)

INSTRUCTIONS = (
    "You are VLA-MCP (FastMCP 3.2): bridge to X Square wall-x (Wall-OSS-0.5 VLA, WALL-WM on Wan, "
    "DMuon co-training) and 2toinf X-VLA 0.9B PEFT for edge agents. Orchestrate worldlabs-mcp, "
    "yahboom-mcp, avatarops for event-joint data. Use vla_status first; vla_weights for HF checkpoints; "
    "vla_xvla for edge PEFT; vla_dataset segment_telemetry; vla_training launch_co_train requires confirm=True."
)

_READ_ONLY = {"readOnlyHint": True}
_MUTATING = {"destructiveHint": False, "idempotentHint": False, "openWorldHint": True}
_DESTRUCTIVE = {"destructiveHint": True, "idempotentHint": False, "openWorldHint": True}
# Dialogic envelope: every tool returns {"success": bool, "message": str, ...}.
_OUT = {
    "type": "object",
    "properties": {"success": {"type": "boolean"}, "message": {"type": "string"}},
    "required": ["success"],
}
_ALL_TOOLS: dict[str, Callable[..., Awaitable[Any]]] = {}


def _mount_fleet_proxies(mcp: FastMCP) -> list[str]:
    from fastmcp.server import create_proxy

    cfg = get_config()
    if not cfg.mount_fleet_proxies:
        return []

    mounted: list[str] = []
    raw = cfg.mcp_bridge_urls or os.getenv("VLA_MCP_BRIDGE_URLS", "")
    if not raw:
        peers = FleetBridge.default().peer_urls()
        raw = ",".join(u for u in peers.values() if u)
    for url in raw.split(","):
        url = url.strip()
        if not url:
            continue
        mcp_url = url if url.endswith("/mcp") else url.rstrip("/") + "/mcp"
        try:
            mcp.add_provider(create_proxy(mcp_url))
            mounted.append(mcp_url)
        except Exception as exc:
            logger.warning("fleet_proxy_skipped", url=mcp_url, error=str(exc))
    return mounted


def _add_skills_provider(mcp: FastMCP) -> None:
    try:
        from fastmcp.server.providers.skills import SkillsDirectoryProvider
    except ImportError:
        return
    roots = Path(__file__).resolve().parent / "skills"
    if not roots.is_dir():
        return
    try:
        mcp.add_provider(SkillsDirectoryProvider(roots=roots))
    except Exception as exc:
        logger.warning("skills_provider_skipped", error=str(exc))


def build_mcp() -> FastMCP:
    mcp = FastMCP(
        "vla-mcp",
        version=__version__,
        instructions=INSTRUCTIONS,
    )
    _mount_fleet_proxies(mcp)

    @mcp.tool(annotations=_READ_ONLY, output_schema=_OUT)
    async def vla_pipeline_liveness(stale_hours: int = 168) -> dict[str, Any]:
        """VLA_PIPELINE_LIVENESS - Stale VLA loops and unreachable fleet peers.

        Surfaces when the last E2E pipeline run is older than stale_hours and
        probes worldlabs/robotics/avatar peers for reachability. Intended for
        supervisors (meta-mcp, fleet-agent, aiwatcher) and daily checks.

        ## Return Format
        {"success": bool, "checks": [...], "alerts": [...], "healthy": bool,
         "stale_hours": int}

        ## Examples
        vla_pipeline_liveness()
        vla_pipeline_liveness(stale_hours=48)
        """
        return _wrap(await check_pipeline_liveness(stale_hours=stale_hours), "Liveness checked.")

    @mcp.tool(annotations=_READ_ONLY, output_schema=_OUT)
    async def vla_status() -> dict[str, Any]:
        """VLA_STATUS - Snapshot of Wall-OSS, WALL-WM, DMuon, HF cache, and dataset.

        ## Return Format
        {"success": True, "wall": {...}, "world_model": {...}, "dmuon": {...},
         "xvla": {...}, "weights": [...], "dataset_root": str,
         "dataset_episodes": int, "device": str, "message": str}

        ## Examples
        vla_status()
        """
        cfg = get_config()
        store = DatasetStore.default()
        ep = store.list_episodes(limit=1)
        hf = HFWeightManager.default().list_models()
        return {
            "success": True,
            "wall": WallRunner.default().health(),
            "world_model": WorldModelRunner.default().health(),
            "dmuon": DMuonRunner.default().health(),
            "xvla": XVLAAdapter.default().health(),
            "weights": hf,
            "dataset_root": cfg.dataset_root,
            "dataset_episodes": ep.get("total", 0),
            "device": cfg.device,
            "phase": "0.3.0",
            "message": "VLA stack status.",
        }

    @mcp.tool(annotations=_MUTATING, output_schema=_OUT)
    async def vla_weights(
        operation: Annotated[
            Literal["list_models", "local_status", "download"],
            Field(description="list_models, local_status, or download"),
        ],
        model_key: Annotated[
            str | None,
            Field(description="wall-oss-0.5 or wall-wm (required for download/local_status)"),
        ] = None,
        revision: Annotated[str | None, Field(description="Optional HF git revision")] = None,
    ) -> dict[str, Any]:
        """VLA_WEIGHTS - Hugging Face checkpoint download for Wall-OSS and WALL-WM.

        ## Return Format
        {"success": bool, "models"?: [...], "status"?: {...}, "path"?: str,
         "message"?: str, "error"?: str, "recovery_options"?: [...]}

        ## Examples
        vla_weights(operation="list_models")
        vla_weights(operation="download", model_key="wall-oss-0.5")
        """
        mgr = HFWeightManager.default()
        if operation == "list_models":
            return _wrap(mgr.list_models(), "Models listed.")
        if operation == "local_status":
            return _wrap(mgr.local_status(model_key), "Local weight status.")
        if operation == "download":
            if not model_key:
                return _error_response("model_key required for download", error_type="validation")
            return _wrap(mgr.download(model_key, revision=revision), "Download finished.")
        return _error_response(
            f"Unknown operation: {operation}",
            error_type="unknown_operation",
            extra={"recovery_options": ["list_models", "local_status", "download"]},
        )

    @mcp.tool(annotations=_MUTATING, output_schema=_OUT)
    async def vla_wall(
        operation: Annotated[
            Literal["health", "infer_prepare", "finetune_prepare", "list_tasks", "edge_prepare"],
            Field(description="Wall-OSS-0.5 operation"),
        ],
        task_hint: Annotated[str | None, Field(description="Task hint for infer_prepare")] = None,
        recipe: Annotated[str | None, Field(description="Recipe for finetune_prepare")] = None,
        target: Annotated[str, Field(description="Edge target for edge_prepare")] = "raspbot",
    ) -> dict[str, Any]:
        """VLA_WALL - Portmanteau for Wall-OSS-0.5 VLA (gradient-bridged MoT + flow matching).

        ## Return Format
        {"success": bool, "result"?: {...}, "message"?: str, "error"?: str}

        ## Examples
        vla_wall(operation="health")
        vla_wall(operation="infer_prepare", task_hint="pick up the red cube")
        """
        runner = WallRunner.default()
        if operation == "health":
            return {"success": True, "result": runner.health(), "message": "Wall-OSS-0.5 status."}
        if operation == "infer_prepare":
            return _wrap(runner.infer_prepare(task_hint=task_hint), "Infer prep ready.")
        if operation == "finetune_prepare":
            return _wrap(runner.finetune_prepare(recipe=recipe), "Finetune prep ready.")
        if operation == "list_tasks":
            return _wrap(runner.list_tasks(), "Tasks listed.")
        if operation == "edge_prepare":
            return _wrap(runner.edge_prepare(target=target), "Edge prep ready.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_MUTATING, output_schema=_OUT)
    async def vla_xvla(
        operation: Annotated[
            Literal[
                "health",
                "list_targets",
                "peft_config_template",
                "peft_prepare",
                "edge_prepare",
                "infer_prepare",
            ],
            Field(description="X-VLA edge-adapter operation"),
        ],
        target: Annotated[str, Field(description="Edge agent target")] = "raspbot",
        rank: Annotated[int, Field(description="PEFT rank for peft_prepare")] = 8,
        write: Annotated[bool, Field(description="Write adapter files (confirm-gated via REST)")] = False,
        task_hint: Annotated[str | None, Field(description="Task hint for infer_prepare")] = None,
    ) -> dict[str, Any]:
        """VLA_XVLA - X-VLA 0.9B flow-matching VLA with PEFT for edge agents (Raspbot/Boomy).

        ## Return Format
        {"success": bool, "result"?: {...}, "message"?: str, "error"?: str}

        ## Examples
        vla_xvla(operation="health")
        vla_xvla(operation="peft_config_template", target="raspbot", rank=8)
        """
        adapter = XVLAAdapter.default()
        if operation == "health":
            return {"success": True, "result": adapter.health(), "message": "X-VLA edge adapter status."}
        if operation == "list_targets":
            return _wrap(adapter.list_targets(), "Targets listed.")
        if operation == "peft_config_template":
            return _wrap(adapter.peft_config_template(target=target, rank=rank), "PEFT template ready.")
        if operation == "peft_prepare":
            return _wrap(adapter.peft_prepare(target=target, rank=rank, write=write), "PEFT prep ready.")
        if operation == "edge_prepare":
            return _wrap(adapter.edge_prepare(target=target), "Edge prep ready.")
        if operation == "infer_prepare":
            return _wrap(adapter.infer_prepare(target=target, task_hint=task_hint), "Infer prep ready.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_MUTATING, output_schema=_OUT)
    async def vla_world_model(
        operation: Annotated[
            Literal[
                "health",
                "train_prepare",
                "predict_prepare",
                "event_vocab",
                "genie4_health",
                "genie4_rollout_prepare",
            ],
            Field(description="World-model operation (WALL-WM / Genie 4)"),
        ],
        notes: Annotated[str | None, Field(description="Notes for train_prepare")] = None,
        horizon_steps: Annotated[int, Field(description="Rollout horizon for predict_prepare / genie4")] = 16,
        scenario_prompt: Annotated[
            str, Field(description="Natural language scenario description for Genie 4 rollout")
        ] = "Tiled floor with unexpected moving obstacles",
    ) -> dict[str, Any]:
        """VLA_WORLD_MODEL - World action models (WALL-WM + Google DeepMind Genie 4).

        ## Return Format
        {"success": bool, "result"?: {...}, "message"?: str, "error"?: str}

        ## Examples
        vla_world_model(operation="health")
        vla_world_model(operation="genie4_health")
        vla_world_model(operation="genie4_rollout_prepare", scenario_prompt="wet tiles with obstacle")
        """
        runner = WorldModelRunner.default()
        if operation == "health":
            return {"success": True, "result": runner.health(), "message": "WALL-WM status."}
        if operation == "train_prepare":
            return _wrap(runner.train_prepare(notes=notes), "Train prep ready.")
        if operation == "predict_prepare":
            return _wrap(runner.predict_prepare(horizon_steps=horizon_steps), "Predict prep ready.")
        if operation == "event_vocab":
            return _wrap(runner.event_vocab(), "Event vocabulary.")
        if operation == "genie4_health":
            return {"success": True, "result": runner.genie4_health(), "message": "Genie 4 world model status."}
        if operation == "genie4_rollout_prepare":
            return _wrap(
                runner.genie4_rollout_prepare(scenario_prompt=scenario_prompt, horizon_steps=horizon_steps),
                "Genie 4 rollout prepared.",
            )
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_DESTRUCTIVE, output_schema=_OUT)
    async def vla_dataset(
        operation: Annotated[
            Literal[
                "ingest_episode",
                "list_episodes",
                "export_shard",
                "export_numpy_shard",
                "validate_multiview",
                "segment_telemetry",
            ],
            Field(description="Dataset registry operation"),
        ],
        source: Annotated[str | None, Field(description="Episode source label")] = None,
        events: Annotated[list[str] | None, Field(description="Event-joint tags")] = None,
        video_paths: Annotated[list[str] | None, Field(description="Multiview video paths")] = None,
        action_path: Annotated[str | None, Field(description="Action trajectory file")] = None,
        actions: Annotated[list[Any] | None, Field(description="Inline action rows")] = None,
        metadata: Annotated[dict[str, Any] | None, Field(description="Episode metadata")] = None,
        telemetry: Annotated[
            list[dict[str, Any]] | None, Field(description="Telemetry rows for segment_telemetry")
        ] = None,
        limit: Annotated[int, Field(description="Page size for list_episodes")] = 50,
        offset: Annotated[int, Field(description="Offset for list_episodes")] = 0,
        shard_name: Annotated[str | None, Field(description="Shard name for export operations")] = None,
        episode_ids: Annotated[list[str] | None, Field(description="Episode ids for export")] = None,
    ) -> dict[str, Any]:
        """VLA_DATASET - Event-grounded trajectory registry and numpy export for DMuon.

        ## Return Format
        {"success": bool, "episodes"?: [...], "total"?: int, "shard"?: str,
         "message"?: str, "error"?: str, "error_type"?: str}

        ## Examples
        vla_dataset(operation="list_episodes", limit=10)
        vla_dataset(operation="segment_telemetry", source="boomy_b", telemetry=[...])
        vla_dataset(operation="export_numpy_shard", shard_name="train_001")
        """
        store = DatasetStore.default()
        if operation == "ingest_episode":
            if not source or not events:
                return _error_response("source and events required", error_type="validation")
            return _wrap(
                store.ingest_episode(
                    source=source,
                    events=events,
                    video_paths=video_paths,
                    action_path=action_path,
                    actions=actions,
                    metadata=metadata,
                ),
                "Episode ingested.",
            )
        if operation == "segment_telemetry":
            if not source or not telemetry:
                return _error_response("source and telemetry required", error_type="validation")
            return _wrap(
                store.segment_and_ingest(
                    source=source,
                    telemetry=telemetry,
                    video_paths=video_paths,
                    action_path=action_path,
                    actions=actions,
                    metadata=metadata,
                ),
                "Telemetry segmented and ingested.",
            )
        if operation == "list_episodes":
            return _wrap(store.list_episodes(limit=limit, offset=offset), "Episodes listed.")
        if operation == "export_shard":
            if not shard_name:
                return _error_response("shard_name required", error_type="validation")
            return _wrap(store.export_shard(shard_name=shard_name, episode_ids=episode_ids), "Shard exported.")
        if operation == "export_numpy_shard":
            if not shard_name:
                return _error_response("shard_name required", error_type="validation")
            return _wrap(
                store.export_numpy_shard(shard_name=shard_name, episode_ids=episode_ids), "Numpy shard exported."
            )
        if operation == "validate_multiview":
            paths = video_paths or []
            if not paths:
                return _error_response("video_paths required", error_type="validation")
            return _wrap(store.validate_multiview(video_paths=paths), "Multiview validated.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_READ_ONLY, output_schema=_OUT)
    async def vla_events(
        operation: Annotated[Literal["segment", "vocab"], Field(description="segment or vocab")],
        samples: Annotated[
            list[dict[str, Any]] | None,
            Field(description="Telemetry rows for segment (timestamp, velocity, contact_force, ...)"),
        ] = None,
    ) -> dict[str, Any]:
        """VLA_EVENTS - Event-joint segmentation (WALL-WM style, not equilong chunks).

        ## Return Format
        {"success": bool, "segments"?: [...], "vocab"?: [...], "message"?: str,
         "error"?: str, "error_type"?: str}

        ## Examples
        vla_events(operation="vocab")
        vla_events(operation="segment", samples=[{"timestamp": 0.0, "velocity": 0.5}])
        """
        seg = EventSegmenter()
        if operation == "vocab":
            return _wrap(seg.vocab(), "Event vocabulary.")
        if operation == "segment":
            if not samples:
                return _error_response("samples required", error_type="validation")
            return _wrap(seg.segment(samples), "Telemetry segmented.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_DESTRUCTIVE, output_schema=_OUT)
    async def vla_training(
        operation: Annotated[
            Literal[
                "health",
                "co_train_prepare",
                "config_template",
                "introspect_train_args",
                "launch_co_train",
                "job_status",
                "job_log",
                "stop_job",
            ],
            Field(description="DMuon training operation"),
        ],
        dataset_shard: Annotated[str | None, Field(description="Export shard for training")] = None,
        confirm: Annotated[bool, Field(description="Must be True to start GPU subprocess (launch_co_train)")] = False,
        dry_run: Annotated[bool, Field(description="Preview command without launching")] = False,
        job_id: Annotated[str | None, Field(description="Job id for job_status/job_log/stop_job")] = None,
        log_offset: Annotated[int, Field(description="Log offset for job_log")] = 0,
        extra_args: Annotated[list[str] | None, Field(description="Extra CLI args for upstream train script")] = None,
    ) -> dict[str, Any]:
        """VLA_TRAINING - DMuon co-training launch and job tracking.

        ## Return Format
        {"success": bool, "job_id"?: str, "status"?: str, "command"?: [...],
         "message"?: str, "error"?: str}

        ## Examples
        vla_training(operation="health")
        vla_training(operation="launch_co_train", dataset_shard="train_001", dry_run=True)
        vla_training(operation="launch_co_train", dataset_shard="train_001", confirm=True)
        """
        runner = DMuonRunner.default()
        if operation == "health":
            return {"success": True, "result": runner.health(), "message": "DMuon status."}
        if operation == "co_train_prepare":
            return _wrap(runner.co_train_prepare(dataset_shard=dataset_shard), "Co-train prep ready.")
        if operation == "config_template":
            return _wrap(runner.config_template(), "Config template ready.")
        if operation == "introspect_train_args":
            return _wrap(runner.introspect_train_args(), "Train args introspected.")
        if operation == "launch_co_train":
            return _wrap(
                await runner.launch_co_train(
                    confirm=confirm,
                    dataset_shard=dataset_shard,
                    extra_args=extra_args,
                    dry_run=dry_run,
                ),
                "Co-train launched." if confirm and not dry_run else "Co-train dry run.",
            )
        if operation == "job_status":
            return _wrap(runner.job_status(job_id=job_id), "Job status.")
        if operation == "job_log":
            if not job_id:
                return _error_response("job_id required for job_log", error_type="validation")
            return _wrap(runner.job_log(job_id, offset=log_offset), "Job log tail.")
        if operation == "stop_job":
            if not job_id:
                return _error_response("job_id required for stop_job", error_type="validation")
            return _wrap(runner.stop_job(job_id), "Stop requested.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_MUTATING, output_schema=_OUT)
    async def vla_pipeline(
        operation: Annotated[Literal["describe", "run", "last_run"], Field(description="Pipeline operation")],
        live: Annotated[bool, Field(description="Live fleet loop (default simulate)")] = False,
        shard_name: Annotated[str | None, Field(description="Export shard name")] = None,
        include_failures: Annotated[bool, Field(description="Include failure trajectories")] = True,
        room_style: Annotated[str, Field(description="Room style for generation")] = "cluttered_indoor",
        fallback_simulate: Annotated[bool, Field(description="Simulate when peers unreachable")] = True,
        boomy_demo: Annotated[str | None, Field(description="Boomy demo pattern override")] = None,
        boomy_pattern: Annotated[str, Field(description="Boomy demo pattern")] = "boomy_b",
        generate_world: Annotated[bool | None, Field(description="Generate world via worldlabs-mcp")] = None,
    ) -> dict[str, Any]:
        """VLA_PIPELINE - End-to-end loop: fleet → ingest → numpy export → DMuon dry_run.

        ## Return Format
        {"success": bool, "run_id"?: str, "summary"?: {...}, "message"?: str, "error"?: str}

        ## Examples
        vla_pipeline(operation="describe")
        vla_pipeline(operation="run", live=False)
        vla_pipeline(operation="last_run")
        """
        pipe = PipelineRunner.default()
        if operation == "describe":
            return _wrap(pipe.describe(), "Pipeline described.")
        if operation == "last_run":
            return _wrap(pipe.last_run(), "Last run.")
        if operation == "run":
            return _wrap(
                await pipe.run(
                    live=live,
                    shard_name=shard_name,
                    include_failures=include_failures,
                    room_style=room_style,
                    fallback_simulate=fallback_simulate,
                    boomy_demo=boomy_demo,
                    boomy_pattern=boomy_pattern,
                    generate_world=generate_world,
                ),
                "Pipeline run finished.",
            )
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_DESTRUCTIVE, output_schema=_OUT)
    async def vla_fleet(
        operation: Annotated[
            Literal["bridge_status", "scenario_brief", "list_peers", "call_peer"],
            Field(description="Fleet bridge operation"),
        ],
        room_style: Annotated[str, Field(description="Room style for scenario_brief")] = "cluttered_indoor",
        include_failures: Annotated[bool, Field(description="Include failures in brief")] = True,
        agents: Annotated[list[str] | None, Field(description="Agents for scenario_brief")] = None,
        peer: Annotated[str | None, Field(description="Peer name for call_peer")] = None,
        tool_name: Annotated[str | None, Field(description="Tool name for call_peer")] = None,
        arguments: Annotated[dict[str, Any] | None, Field(description="Tool args for call_peer")] = None,
    ) -> dict[str, Any]:
        """VLA_FLEET - Simulation peers and REST tool bridge.

        ## Return Format
        {"success": bool, "peers"?: {...}, "brief"?: {...}, "result"?: {...},
         "message"?: str, "error"?: str}

        ## Examples
        vla_fleet(operation="list_peers")
        vla_fleet(operation="scenario_brief")
        """
        bridge = FleetBridge.default()
        if operation == "list_peers":
            return {"success": True, "peers": bridge.peer_urls(), "message": "Peers listed."}
        if operation == "bridge_status":
            return _wrap(await bridge.bridge_status(), "Bridge status.")
        if operation == "scenario_brief":
            return _wrap(
                bridge.scenario_brief(
                    room_style=room_style,
                    include_failures=include_failures,
                    agents=agents,
                ),
                "Scenario brief ready.",
            )
        if operation == "call_peer":
            if not peer or not tool_name:
                return _error_response("peer and tool_name required for call_peer", error_type="validation")
            return _wrap(await bridge.call_peer(peer, tool_name, arguments), "Peer call finished.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_MUTATING, output_schema=_OUT)
    async def vla_world(
        operation: Annotated[Literal["describe", "generate"], Field(description="describe or generate")],
        prompt: Annotated[str, Field(description="Scene description for the room generator")] = (
            "cluttered indoor room with a table, chairs, and scattered objects"
        ),
    ) -> dict[str, Any]:
        """VLA_WORLD - Generate a navigable 3D room via worldlabs-mcp; returns the Marble viewer URL.

        ## Return Format
        {"success": bool, "peer"?: str, "viewer_url"?: str, "message"?: str, "error"?: str}

        ## Examples
        vla_world(operation="describe")
        vla_world(operation="generate", prompt="cluttered workshop")
        """
        bridge = FleetBridge.default()
        cfg = get_config()
        if operation == "describe":
            return {
                "success": True,
                "peer": "worldlabs-mcp",
                "peer_url": bridge.peer_urls().get("worldlabs-mcp"),
                "gen_tool": cfg.worldlabs_gen_tool,
                "gen_arg": cfg.worldlabs_gen_arg,
                "message": (
                    "vla_world(operation='generate', prompt=...) bridges to worldlabs-mcp to create "
                    "a 3D room and returns the viewer URL. Set VLA_WORLDLABS_GEN_TOOL / "
                    "VLA_WORLDLABS_GEN_ARG to match the live worldlabs-mcp tool."
                ),
            }
        if operation == "generate":
            if not prompt:
                return _error_response("prompt required for generate", error_type="validation")
            return _wrap(await bridge.generate_world(prompt), "World generation requested.")
        return _error_response(f"Unknown operation: {operation}", error_type="unknown_operation")

    @mcp.tool(annotations=_READ_ONLY, output_schema=_OUT)
    async def vla_agentic_workflow(
        ctx: Context,
        goal: Annotated[str, Field(description="Planning goal for the VLA session")],
        max_steps: Annotated[int, Field(description="Maximum plan steps")] = 10,
    ) -> dict[str, Any]:
        """VLA_AGENTIC_WORKFLOW - Multi-step VLA + world-model session planning.

        ## Return Format
        {"success": bool, "goal": str, "plan"?: str, "fallback_steps": [...],
         "sampling_available": bool, "message": str}

        ## Examples
        vla_agentic_workflow(goal="collect failure trajectories and dry-run co-training")
        """
        fallback_steps = [
            "vla_weights(operation='list_models')",
            "vla_fleet(operation='scenario_brief', include_failures=True)",
            "vla_fleet(operation='call_peer', peer='yahboom', tool_name='...')",
            "vla_dataset(operation='segment_telemetry', ...)",
            "vla_dataset(operation='export_numpy_shard', shard_name='train_001')",
            "vla_pipeline(operation='run', live=False)",
            "vla_training(operation='launch_co_train', confirm=True)",
        ]
        sample_ok = hasattr(ctx, "sample")
        plan: str | None = None
        if sample_ok:
            try:
                prompt = (
                    f"Goal: {goal}\nNumbered plan (max {max_steps} steps) using vla_* tools. "
                    "Include event-joint data and DMuon. No markdown fences."
                )
                out = await ctx.sample(prompt)  # type: ignore[misc]
                plan = getattr(out, "text", None) or str(out)
            except Exception as exc:
                logger.warning("agentic_sample_failed: %s", exc)
        return {
            "success": True,
            "goal": goal,
            "sampling_available": bool(sample_ok),
            "plan": plan,
            "fallback_steps": fallback_steps,
            "message": plan or "Use fallback_steps when sampling unavailable.",
        }

    from .help_content import get_help

    @mcp.tool(annotations=_READ_ONLY, output_schema=_OUT)
    async def vla_help(
        topic: Annotated[str | None, Field(description="Help section id, or omit for overview + topic list")] = None,
    ) -> dict[str, Any]:
        """VLA_HELP - Fleet integration, API keys, tools, and setup documentation.

        Call with no topic for index. Topics: fleet_integration, api_keys, tools,
        configuration, setup, troubleshooting, architecture, prd.

        ## Return Format
        {"success": bool, "topics"?: [...], "markdown"?: str, "error"?: str}

        ## Examples
        vla_help()
        vla_help(topic="tools")
        """
        return _wrap(get_help(topic), "Help topic ready.")

    @mcp.tool(annotations=_DESTRUCTIVE, output_schema=_OUT)
    async def vla_shutdown() -> dict[str, Any]:
        """VLA_SHUTDOWN - Orderly self-termination for agents and the fleet launcher.

        Responds immediately, then exits the process ~500 ms later so depot
        writes and in-flight jobs can flush (same contract as POST /api/shutdown).

        ## Return Format
        {"success": bool, "message": str}

        ## Examples
        vla_shutdown()
        """
        import asyncio as _asyncio
        import os as _os

        async def _exit_later() -> None:
            await _asyncio.sleep(0.5)
            _os._exit(0)

        _task = _asyncio.create_task(_exit_later())
        _task.set_name("vla-shutdown")
        return {"success": True, "message": "vla-mcp shutting down in ~500 ms"}

    register_prompts_and_resources(mcp)
    _add_skills_provider(mcp)

    _ALL_TOOLS.clear()
    _ALL_TOOLS.update(
        {
            "vla_status": vla_status,
            "vla_pipeline_liveness": vla_pipeline_liveness,
            "vla_weights": vla_weights,
            "vla_wall": vla_wall,
            "vla_xvla": vla_xvla,
            "vla_pipeline": vla_pipeline,
            "vla_world_model": vla_world_model,
            "vla_dataset": vla_dataset,
            "vla_events": vla_events,
            "vla_training": vla_training,
            "vla_fleet": vla_fleet,
            "vla_world": vla_world,
            "vla_agentic_workflow": vla_agentic_workflow,
            "vla_help": vla_help,
            "vla_shutdown": vla_shutdown,
        }
    )
    register_prefab_tools(mcp, _ALL_TOOLS)
    register_diary_tool(mcp, _ALL_TOOLS)
    return mcp


mcp = build_mcp()
_mcp_http = mcp.http_app(path="/")
_cfg = get_config()
app = FastAPI(title="VLA-MCP", lifespan=_mcp_http.lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        f"http://127.0.0.1:{_cfg.frontend_port}",
        f"http://localhost:{_cfg.frontend_port}",
        "tauri://localhost",
        "http://tauri.localhost",
        "https://tauri.localhost",
    ],
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1|192\.168\.\d+\.\d+|10\.\d+\.\d+\.\d+|.*\.ts\.net|.*\.tailwind.*)(:\d+)?",
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
setup_webapp(app, mcp, _ALL_TOOLS)
app.mount("/mcp", _mcp_http)


def main() -> None:
    from .transport import run_server

    run_server(mcp, server_name="vla-mcp")


if __name__ == "__main__":
    main()
