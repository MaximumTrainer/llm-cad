"""gen_ai_mesh tool — generate 3D mesh via Meshy API (SPEC 10.2)."""
from __future__ import annotations

import os
from typing import Any

import httpx
from mcp.server.mcpserver import Context, MCPServer

from cad_mcp import detail as mesh_detail
from cad_mcp import mesh_to_brep, meshy, session
from cad_mcp._logging import logged_tool
from cad_mcp.envelope import fail, ok
from cad_mcp.mesh_to_brep import glb_to_brep
from cad_mcp.meshy import MeshyError, MeshyTimeout


def register(mcp: MCPServer) -> None:
    @mcp.tool()
    @logged_tool("gen_ai_mesh")
    async def gen_ai_mesh(
        prompt: str,
        negative_prompt: str = "",
        art_style: str = "realistic",
        topology: str = "triangle",
        target_polycount: int | None = None,
        refine: bool = False,
        ai_model: str = "latest",
        detail: str | None = None,
        ctx: Context | None = None,
    ) -> str:
        """Generate a 3D mesh from a text description using the Meshy API.

        Best for organic shapes (figurines, characters, terrain) that are
        hard to model parametrically with CadQuery.  The result becomes the
        session's current shape -- render_views, validate_mesh, and
        export_model all work on it.

        WARNING: the imported shape is a tessellated B-rep (triangles, not
        NURBS).  Parametric operations like fillet() and shell() will fail.

        Requires MESHY_API_KEY env var.

        Args:
            prompt: Text description of the desired 3D model.
            negative_prompt: Things to avoid in the generation.
            art_style: "realistic" or "sculpture".
            topology: "triangle" or "quad".
            target_polycount: Target polygon count (100-20000). Default
                    from ``detail``: low 2000, medium 4000, high 10000,
                    ultra 20000. The ceiling is the sewing limit
                    (``CAD_MCP_MAX_SEW_TRIS``): a denser mesh is
                    simplified back to it before it becomes a B-rep.
            refine: If True, run a second pass to add textures (slower).
            ai_model: Meshy model version ("latest", "meshy-7", etc.).
            detail: Mesh detail preset (``low``, ``medium``, ``high``,
                    ``ultra``) that picks the default target_polycount.

        Returns:
            JSON report with task_id, mesh stats, and thumbnail URL on
            success; structured error on failure.
        """
        try:
            preset_polycount = mesh_detail.target_polycount(detail)
        except mesh_detail.DetailError as exc:
            return fail("DetailError", str(exc), hint=exc.hint)
        ceiling = mesh_to_brep.MAX_SEW_TRIANGLES
        if target_polycount is None:
            target_polycount = min(preset_polycount, ceiling)
        # The docstring always stated a range; the code never enforced
        # it (CAD-028). The ceiling is the sewing budget: Meshy will
        # build up to 300k faces when remeshing, but mesh_to_brep
        # simplifies anything above MAX_SEW_TRIANGLES back down, so a
        # larger request only costs generation time (issue #53).
        if not 100 <= target_polycount <= ceiling:
            return fail(
                "ValueError",
                f"target_polycount {target_polycount} is out of range.",
                hint=f"Use a value between 100 and {ceiling}.",
            )
        if art_style not in ("realistic", "sculpture"):
            return fail(
                "ValueError",
                f"Unknown art_style {art_style!r}.",
                hint='Use "realistic" or "sculpture".',
            )
        if topology not in ("triangle", "quad"):
            return fail(
                "ValueError",
                f"Unknown topology {topology!r}.",
                hint='Use "triangle" or "quad".',
            )

        api_key = os.environ.get("MESHY_API_KEY", "")
        if not api_key:
            return fail(
                "MissingAPIKey",
                "MESHY_API_KEY is not set.",
                hint=(
                    "Set the MESHY_API_KEY environment variable "
                    "(get a key at https://meshy.ai)."
                ),
            )

        sess = session.for_context(ctx)
        part = sess.get_active_part()

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                task_id = await meshy.create_preview(
                    client,
                    api_key,
                    prompt=prompt,
                    negative_prompt=negative_prompt,
                    art_style=art_style,
                    topology=topology,
                    target_polycount=target_polycount,
                    ai_model=ai_model,
                )

                result = await meshy.poll_until_done(
                    client, api_key, task_id, meshy.PREVIEW_TIMEOUT_S
                )

                glb_url = result.model_urls.get("glb", "")
                if not glb_url:
                    return _err("No GLB URL in Meshy response", task_id)

                meshy_dir = sess.tmpdir / "meshy"
                glb_path = meshy_dir / f"{task_id}.glb"
                await meshy.download_glb(client, glb_url, glb_path)

                if refine:
                    refine_id = await meshy.create_refine(
                        client, api_key, task_id
                    )
                    result = await meshy.poll_until_done(
                        client, api_key, refine_id, meshy.REFINE_TIMEOUT_S
                    )
                    refined_glb_url = result.model_urls.get("glb", "")
                    if refined_glb_url:
                        glb_path = meshy_dir / f"{refine_id}.glb"
                        await meshy.download_glb(
                            client, refined_glb_url, glb_path
                        )
                    task_id = refine_id

        except MeshyTimeout as exc:
            return fail(
                "GenerationTimeout",
                f"Meshy task {exc.task_id} did not finish in time.",
                hint="Retry, or simplify the prompt.",
                task_id=exc.task_id,
            )
        except MeshyError as exc:
            return fail(
                "MeshyAPIError",
                f"HTTP {exc.status}: {exc}",
                hint=exc.hint,
                status=exc.status,
            )

        brep_path = sess.brep_path()
        try:
            stats = glb_to_brep(glb_path, brep_path)
        except Exception as exc:
            return _err(f"Mesh import failed: {exc}", task_id)

        # Provenance, not a synthetic code-history entry. SPEC §8 makes
        # code history the source of truth and the BREP a cache; this
        # geometry cannot be reproduced from code, so recording a comment
        # in the history meant a later execute_cad(mode="append") replayed
        # a comment plus new code and silently destroyed the mesh
        # (CAD-022). execute_cad now refuses on an ai_mesh part instead.
        part.source = "ai_mesh"
        part.ai_prompt = prompt
        part.ai_glb_path = str(glb_path)
        part.code_history = []
        part.bbox = stats.get("bbox")

        report: dict[str, Any] = {
            "ok": True,
            "task_id": task_id,
            "status": result.status,
            "thumbnail_url": result.thumbnail_url,
            "vertex_count": stats["vertex_count"],
            "face_count": stats["face_count"],
            "format": "glb",
            "glb_path": str(glb_path),
        "bbox": stats.get("bbox"),
        "source": "ai_mesh",
        "reproducible_from_code": False,
        "simplified": stats.get("simplified", False),
        "original_face_count": stats.get("original_face_count"),
            "note": (
                "Imported as a tessellated B-rep (triangles, not NURBS). "
                "fillet/shell/chamfer WILL fail on it. The geometry is "
                "not reproducible from code, so execute_cad will refuse "
                "to run against this part rather than destroy it — use "
                "create_part to model parametric geometry alongside it. "
                "The GLB is kept at glb_path so the mesh can be "
                "re-imported."
            ),
        }
        headline = (
            f"Generated mesh for {prompt!r}: {stats['face_count']} faces, "
            f"{stats['vertex_count']} vertices (task {task_id})."
        )
        if stats.get("simplified"):
            headline += (
                f" Simplified from {stats['original_face_count']} "
                f"triangles to stay within the import budget."
            )
        headline += (
            " Tessellated B-rep — do NOT use fillet/shell/chamfer."
        )
        return ok(headline, **report)


def _err(message: str, task_id: str) -> str:
    return fail("ImportError", message, task_id=task_id)
