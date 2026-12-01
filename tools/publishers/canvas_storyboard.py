"""Export an ai-short-film project as an Infinite Canvas storyboard.

Builds an importable canvas archive (the canvas 1.0 work archive: `works.json`
version 4 plus `files/<i>`) from a project's artifacts: character and location
cards wired to their frozen reference images, one shot node per scene wired to
its references in prompt order, each accepted clip as a video node behind its
shot, and a timeline. The node types come from the canvas `film` plugin
(`film:shot`, `film:card`, `film:timeline`); without the plugin the canvas
keeps them as placeholders and the images and videos still show.

For live sync the same storyboard is returned as `import_input`, the input of
the film plugin's `film:import-storyboard` agent tool (MCP name
`plugin_call_film_import-storyboard`). It carries URLs, not file bytes, so the
reference images and takes come along only when `media_base_url` points at a
server the browser can reach; the plugin then stores them on the canvas.
`film:read-storyboard` reads the canvas edits back.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import shutil
import subprocess
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tools.base_tool import (
    BaseTool,
    Determinism,
    ExecutionMode,
    ResourceProfile,
    ToolResult,
    ToolRuntime,
    ToolStability,
    ToolTier,
)

ARTIFACT_NAMES = ("proposal_packet", "script", "scene_plan", "asset_manifest")
CARD_W, CARD_H, IMAGE_W = 340, 150, 160
SHOT_W, SHOT_H, TAKE_W = 360, 300, 320
GAP = 48


def load_artifacts(project_dir: Path) -> dict[str, dict]:
    """artifacts/<name>.json first, then artifacts embedded in checkpoints."""
    found: dict[str, dict] = {}
    for name in ARTIFACT_NAMES:
        path = project_dir / "artifacts" / f"{name}.json"
        if path.is_file():
            found[name] = json.loads(path.read_text(encoding="utf-8"))
    for checkpoint in sorted(project_dir.glob("checkpoint_*.json"), key=lambda p: p.stat().st_mtime):
        try:
            payload = json.loads(checkpoint.read_text(encoding="utf-8")).get("artifacts") or {}
        except (OSError, ValueError):
            continue
        for name, value in payload.items():
            if name in ARTIFACT_NAMES and name not in found and isinstance(value, dict):
                found[name] = value
    return found


def resolve(project_dir: Path, raw: str) -> Path | None:
    if not raw:
        return None
    path = Path(raw)
    for candidate in ([path] if path.is_absolute() else [project_dir / path, Path.cwd() / path]):
        if candidate.is_file():
            return candidate
    return None


def media_info(path: Path) -> dict[str, Any]:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    info: dict[str, Any] = {"mimeType": mime, "bytes": path.stat().st_size}
    if mime.startswith("image/"):
        try:
            from PIL import Image

            with Image.open(path) as image:
                info["naturalWidth"], info["naturalHeight"] = image.size
        except Exception:
            pass
    elif mime.startswith("video/") and shutil.which("ffprobe"):
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration", "-of", "json", str(path)],
                capture_output=True, text=True, check=True,
            ).stdout
            data = json.loads(out)
            stream = (data.get("streams") or [{}])[0]
            info["naturalWidth"], info["naturalHeight"] = stream.get("width"), stream.get("height")
            info["durationMs"] = round(float(data.get("format", {}).get("duration", 0)) * 1000)
        except (subprocess.CalledProcessError, ValueError):
            pass
    return info


def fitted_height(info: dict[str, Any], width: int, fallback: int) -> int:
    w, h = info.get("naturalWidth"), info.get("naturalHeight")
    return round(width * h / w) if w and h else fallback


class CanvasStoryboard(BaseTool):
    name = "canvas_storyboard"
    version = "0.2.0"
    tier = ToolTier.PUBLISH
    capability = "storyboard_export"
    provider = "infinite_canvas"
    stability = ToolStability.BETA
    execution_mode = ExecutionMode.SYNC
    determinism = Determinism.DETERMINISTIC
    runtime = ToolRuntime.LOCAL

    dependencies = []
    install_instructions = (
        "No setup needed to export. To view it, open Infinite Canvas 1.0 or later, enable the 'film' plugin "
        "(plugins/film in the canvas repo), and import the archive from the works library."
    )
    capabilities = ["export_canvas_archive", "film_plugin_import"]
    supports = {"reference_images": True, "accepted_clips": True, "film_plugin_import": True}
    best_for = [
        "reviewing an ai-short-film storyboard visually: cards, shots, references and takes on one canvas",
        "handing a storyboard to someone who will re-generate or swap shots by hand on the canvas",
    ]
    not_good_for = ["pipelines other than ai-short-film (needs story_bible and metadata.shots)"]
    resource_profile = ResourceProfile(cpu_cores=1, ram_mb=512, vram_mb=0, disk_mb=2000)
    side_effects = ["writes the canvas archive to output_path"]

    input_schema = {
        "type": "object",
        "required": ["project_dir"],
        "properties": {
            "project_dir": {"type": "string", "description": "projects/<project-id>"},
            "output_path": {"type": "string", "description": "Archive path; defaults to <project_dir>/renders/<id>.canvas.zip."},
            "title": {"type": "string", "description": "Canvas title; defaults to the script title."},
            "include_videos": {"type": "boolean", "default": True, "description": "Embed accepted clips (larger archive)."},
            "media_base_url": {"type": "string", "description": "Optional URL prefix that serves project files, used only in import_input."},
        },
    }
    output_schema = {
        "type": "object",
        "properties": {"output": {"type": "string"}, "nodes": {"type": "integer"}, "import_input": {"type": "object"}, "warnings": {"type": "array"}},
    }

    def estimate_cost(self, inputs: dict[str, Any]) -> float:
        return 0.0

    def estimate_runtime(self, inputs: dict[str, Any]) -> float:
        return 5.0

    def execute(self, inputs: dict[str, Any]) -> ToolResult:
        started = time.monotonic()
        project_dir = Path(inputs["project_dir"])
        artifacts = load_artifacts(project_dir)
        missing = [name for name in ("script", "scene_plan") if name not in artifacts]
        if missing:
            return ToolResult(success=False, error=f"{project_dir} has no {', '.join(missing)} artifact yet")
        script, plan = artifacts["script"], artifacts["scene_plan"]
        manifest = artifacts.get("asset_manifest", {"assets": []})
        bible = (script.get("metadata") or {}).get("story_bible") or {}
        shots = (plan.get("metadata") or {}).get("shots") or {}
        sections = {s["id"]: s for s in script.get("sections", [])}
        assets = manifest.get("assets", [])
        warnings: list[str] = []
        include_videos = inputs.get("include_videos", True)
        base_url = (inputs.get("media_base_url") or "").rstrip("/")

        nodes: list[dict] = []
        connections: list[dict] = []
        files: list[tuple[str, str, Path, dict]] = []  # (collection, key, path, info)

        def live_url(path: Path) -> str:
            if not base_url or not path.resolve().is_relative_to(project_dir.resolve()):
                return ""
            return f"{base_url}/{path.resolve().relative_to(project_dir.resolve()).as_posix()}"

        def media_node(node_id: str, kind: str, path: Path, title: str, x: float, y: float, width: int) -> dict:
            info = media_info(path)
            key = "om-" + hashlib.sha1(str(path.resolve()).encode()).hexdigest()[:16]
            collection = "images" if kind == "image" else "media"
            if not any(f[0] == collection and f[1] == key for f in files):
                files.append((collection, key, path, info))
            height = fitted_height(info, width, 180 if kind == "video" else width)
            metadata = {"content": "", "storageKey": key, "status": "success", **{k: v for k, v in info.items() if v is not None}}
            node = {"id": node_id, "type": kind, "title": title, "position": {"x": x, "y": y}, "width": width, "height": height, "metadata": metadata}
            nodes.append(node)
            return node

        def connect(src: str, dst: str):
            connections.append({"id": f"conn-{src}-{dst}", "fromNodeId": src, "toNodeId": dst})

        # Live-sync input for the film plugin's `film:import-storyboard` agent tool.
        live_cards: list[dict] = []
        live_shots: list[dict] = []

        # Cards: characters then locations, each with its canonical reference image on the left.
        card_ids: dict[str, str] = {}
        entries = [("character", c) for c in bible.get("characters", [])] + [("location", l) for l in bible.get("locations", [])]
        for column, (kind, entry) in enumerate(entries):
            ident = entry.get("id") or f"{kind}{column + 1}"
            name = entry.get("name") or ident
            x = column * (IMAGE_W + CARD_W + GAP * 2)
            y = 260
            ref = next(
                (
                    a for a in assets
                    if a.get("subtype") == f"{kind}_ref"
                    and (Path(a.get("path", "")).stem == ident or a.get("id") in (ident, f"ref-{ident}"))
                ),
                None,
            )
            ref_path = resolve(project_dir, ref.get("path", "")) if ref else None
            card_id = f"card-{ident}"
            card_ids[f"{kind}:{ident}"] = card_id
            card_meta = {
                "cardKind": kind, "cardName": name, "speakerId": entry.get("speaker_id", ""),
                "cardDescription": entry.get("card", ""), "voice": entry.get("voice", ""),
            }
            live_card = {"key": f"{kind}:{ident}", "kind": kind, "name": name, "speakerId": card_meta["speakerId"], "description": card_meta["cardDescription"], "voice": card_meta["voice"]}
            if ref_path:
                image = media_node(f"ref-{ident}", "image", ref_path, f"{name} 参考", x, y, IMAGE_W)
                connect(image["id"], card_id)
                if live_url(ref_path):
                    live_card["imageUrl"] = live_url(ref_path)
            else:
                warnings.append(f"no reference image for {kind}:{ident}")
            live_cards.append(live_card)
            nodes.append({
                "id": card_id, "type": "film:card", "title": name,
                "position": {"x": x + IMAGE_W + GAP, "y": y}, "width": CARD_W, "height": CARD_H,
                "metadata": card_meta,
            })

        # Shots in scene order, references wired in prompt order, accepted clip behind each shot.
        shots_y = 260 + CARD_H + 220
        accepted = 0
        for order, scene in enumerate(plan.get("scenes", []), 1):
            scene_id = scene["id"]
            spec = shots.get(scene_id, {})
            section = sections.get(scene.get("script_section_id") or scene_id, {})
            x = (order - 1) * (SHOT_W + GAP)
            clip = next((a for a in reversed(assets) if a.get("type") == "video" and a.get("scene_id") == scene_id), None)
            clip_path = resolve(project_dir, clip.get("path", "")) if clip else None
            shot_id = f"shot-{scene_id}"
            shot_meta = {
                "shotId": scene_id, "order": order,
                "duration": spec.get("duration") or round(scene["end_seconds"] - scene["start_seconds"], 3),
                "dialogue": section.get("text", ""), "action": scene.get("description", ""),
                "continuity": spec.get("continuity_to_next", ""), "prompt": spec.get("prompt", ""),
                "shotStatus": "accepted" if clip_path else "planned", "takeCount": 1 if clip_path else 0,
            }
            shot_node = {
                "id": shot_id, "type": "film:shot", "title": scene_id,
                "position": {"x": x, "y": shots_y}, "width": SHOT_W, "height": SHOT_H,
                "metadata": shot_meta,
            }
            nodes.append(shot_node)
            refs = []
            for ref in spec.get("references", []):
                if ref in card_ids:
                    connect(card_ids[ref], shot_id)
                    refs.append(ref)
                else:
                    warnings.append(f"{scene_id}: reference {ref} has no card in the story bible")
            live_shot = {
                "shotId": scene_id, "order": order, "duration": shot_meta["duration"], "dialogue": shot_meta["dialogue"],
                "action": shot_meta["action"], "continuity": shot_meta["continuity"], "prompt": shot_meta["prompt"],
                "refs": refs, "status": shot_meta["shotStatus"],
            }
            if clip_path and include_videos:
                take = media_node(f"take-{scene_id}", "video", clip_path, f"{scene_id} · 采用", x + (SHOT_W - TAKE_W) / 2, shots_y + SHOT_H + GAP, TAKE_W)
                connect(shot_id, take["id"])
                shot_meta["acceptedVideoId"] = take["id"]
                if live_url(clip_path):
                    live_shot["takes"] = [{"url": live_url(clip_path), "title": f"{scene_id} · 采用", "accepted": True}]
            if clip_path:
                accepted += 1
            live_shots.append(live_shot)

        width = max(720, len(plan.get("scenes", [])) * (SHOT_W + GAP) - GAP)
        nodes.insert(0, {"id": "timeline", "type": "film:timeline", "title": "时间线", "position": {"x": 0, "y": 0}, "width": width, "height": 180, "metadata": {}})

        title = inputs.get("title") or script.get("title") or project_dir.name
        now = datetime.now(timezone.utc).isoformat()
        canvas_id = f"om-{hashlib.sha1(str(project_dir.resolve()).encode()).hexdigest()[:12]}"
        document = {"schemaVersion": 1, "id": canvas_id, "title": title, "createdAt": now, "updatedAt": now, "nodes": nodes, "connections": connections}
        entry = {
            "kind": "canvas", "document": document, "threads": [],
            "preferences": {"viewport": {"x": 80, "y": 80, "k": 0.6}, "backgroundMode": "dots", "showImageInfo": False},
            "activeThreadId": None,
        }
        file_table = []
        output = Path(inputs.get("output_path") or project_dir / "renders" / f"{project_dir.name}.canvas.zip")
        output.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(output, "w", zipfile.ZIP_STORED) as archive:
            # The canvas checks that files/<i> holds exactly the i-th listed file and nothing else is in the zip.
            for index, (collection, key, path, info) in enumerate(files):
                member = f"files/{index}"
                archive.write(path, member)
                file_table.append({"resource": {"collection": collection, "key": key}, "path": member, "mime": info["mimeType"], "bytes": info["bytes"]})
            data = {"app": "infinite-canvas", "version": 4, "entries": [entry], "files": file_table}
            archive.writestr("works.json", json.dumps(data, ensure_ascii=False))

        import_input = {"cards": live_cards, "shots": live_shots}
        if not base_url:
            warnings.append("no media_base_url: the live import carries no reference images or takes")

        return ToolResult(
            success=True,
            data={
                "output": str(output),
                "canvas_id": canvas_id,
                "title": title,
                "nodes": len(nodes),
                "connections": len(connections),
                "shots": len(plan.get("scenes", [])),
                "accepted_shots": accepted,
                "embedded_files": len(file_table),
                "warnings": warnings,
                "import_input": import_input,
            },
            artifacts=[str(output)],
            cost_usd=0.0,
            duration_seconds=time.monotonic() - started,
        )
