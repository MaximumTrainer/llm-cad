"""export_model tool -- export model to various formats (assembly-aware)."""
from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context, MCPServer

from cad_mcp import detail as mesh_detail
from cad_mcp import export, session
from cad_mcp._logging import logged_tool
from cad_mcp.envelope import fail, ok
from cad_mcp.paths import (
    UnsafeFilename,
    unique_output_path,
    validate_filename,
)


def register(mcp: MCPServer) -> None:
    @mcp.tool()
    @logged_tool("export_model")
    def export_model(
        format: str,
        filename: str | None = None,
        tolerance: float | None = None,
        parts: str | list[str] | None = None,
        detail: str | None = None,
        angular_tolerance: float | None = None,
        ctx: Context | None = None,
    ) -> str:
        """Export the current model to a file.

        STEP exports preserve the exact B-rep geometry.  STL, 3MF, and
        GLB export from a tessellated mesh whose resolution is set by
        ``detail``, or exactly by ``tolerance`` / ``angular_tolerance``.

        For multi-part assemblies: exports each requested part
        individually plus a combined assembly file.

        Args:
            format: Output format — ``step``, ``stl``, ``3mf``, or ``glb``.
            filename: Base filename (extension added automatically).
                      Defaults to ``model.<ext>``.
            tolerance: Linear tessellation deflection in mm for mesh
                       formats (min 0.01). Smaller = finer mesh. Overrides
                       the preset. Default: from ``detail``.
            parts: ``"all"`` (default), ``"active"``, or a list of
                   part names to export.
            detail: Mesh detail preset: ``low``, ``medium`` (the old
                    fixed 0.1 mm / 0.1 rad), ``high`` (default, 0.05 mm /
                    0.05 rad) or ``ultra``. Server default set by
                    ``CAD_MCP_DETAIL``.
            angular_tolerance: Angular deflection in radians for curved
                    faces (0.02-1.6). Smaller = rounder curves. Overrides
                    the preset.

        Returns:
            JSON with ``path``, ``size_bytes``, and ``format`` for each
            exported file.
        """
        sess = session.for_context(ctx)
        fmt = format.lower()

        try:
            tess = mesh_detail.resolve(detail, tolerance, angular_tolerance)
        except mesh_detail.DetailError as exc:
            return fail("DetailError", str(exc), hint=exc.hint)

        if fmt not in export.EXPORTERS:
            return fail(
                "ValueError",
                f"Unsupported format '{fmt}'.",
                hint=f"Choose from: {list(export.EXPORTERS)}.",
            )

        if parts is None or parts == "all":
            export_names = [
                n for n in sess.parts if sess.has_model(n)
            ]
        elif parts == "active":
            export_names = [sess.active_part]
        elif isinstance(parts, list):
            bad = [n for n in parts if n not in sess.parts]
            if bad:
                return fail(
                    "PartNotFound",
                    f"Unknown parts: {bad}.",
                    hint=f"Available: {list(sess.parts)}.",
                )
            export_names = [n for n in parts if sess.has_model(n)]
        else:
            return fail(
                "ValueError",
                f"Invalid parts value: {parts!r}.",
                hint='Use "all", "active", or a list of part names.',
            )

        if not export_names:
            return fail(
                "NoModel",
                "No model to export.",
                hint="Run execute_cad to create geometry first.",
            )

        ext = export.FORMAT_EXTENSIONS[fmt]
        base = filename or "model"
        if base.endswith(ext):
            base = base[: -len(ext)]
        try:
            validate_filename(base)
        except UnsafeFilename as exc:
            return fail("UnsafeFilename", str(exc))

        output_dir = sess.output_dir()

        if len(export_names) == 1:
            return _export_single(
                sess, export_names[0], output_dir, fmt, base, ext, tess
            )

        return _export_multi(
            sess, export_names, output_dir, fmt, base, ext, tess
        )


def _export_single(
    sess: session.Session,
    part_name: str,
    output_dir: Any,
    fmt: str,
    base: str,
    ext: str,
    tess: mesh_detail.Tessellation,
) -> str:
    """Export a single part (backward-compat path)."""
    brep = sess.brep_path(part_name)
    fname = f"{base}{ext}"

    try:
        result = export.export_model(
            brep, output_dir, fmt, fname, tess.linear, tess.angular
        )
    except ValueError as exc:
        return fail("ValueError", str(exc))
    except Exception as exc:
        return fail(type(exc).__name__, f"Export failed: {exc}")

    sess.exports.append({"format": fmt, "path": result["path"]})
    if fmt != "step":
        result["tessellation"] = tess.as_report()
    return ok(
        f"Exported {fmt.upper()} to {result['path']} "
        f"({result['size_bytes']} bytes)",
        **result,
    )


def _export_multi(
    sess: session.Session,
    export_names: list[str],
    output_dir: Any,
    fmt: str,
    base: str,
    ext: str,
    tess: mesh_detail.Tessellation,
) -> str:
    """Export multiple parts individually + combined assembly."""
    output_dir.mkdir(parents=True, exist_ok=True)
    exported: list[dict[str, Any]] = []

    for name in export_names:
        brep = sess.brep_path(name)
        fname = f"{base}_{name}{ext}"
        try:
            result = export.export_model(
                brep, output_dir, fmt, fname, tess.linear, tess.angular
            )
            result["part"] = name
            exported.append(result)
            sess.exports.append({"format": fmt, "path": result["path"]})
        except Exception as exc:
            exported.append({
                "part": name,
                "error": f"{type(exc).__name__}: {exc}",
            })

    assembly_path = unique_output_path(
        output_dir, f"{base}_assembly{ext}"
    )
    assembly_result: dict[str, Any] = {}
    try:
        if fmt == "step":
            parts_data = [
                (
                    name,
                    sess.brep_path(name),
                    sess.parts[name].translate,
                    sess.parts[name].rotate,
                )
                for name in export_names
            ]
            export.export_assembly_step(parts_data, assembly_path)
        else:
            parts_data_mesh = [
                (
                    sess.brep_path(name),
                    sess.parts[name].translate,
                    sess.parts[name].rotate,
                )
                for name in export_names
            ]
            export.export_assembly_mesh(
                parts_data_mesh, assembly_path, fmt, tess.linear, tess.angular
            )

        assembly_result = {
            "path": str(assembly_path),
            "size_bytes": assembly_path.stat().st_size,
            "format": fmt,
            "filename": assembly_path.name,
            "part": "assembly",
        }
        sess.exports.append({
            "format": fmt,
            "path": str(assembly_path),
        })
    except Exception as exc:
        assembly_result = {
            "part": "assembly",
            "error": f"{type(exc).__name__}: {exc}",
        }

    exported.append(assembly_result)

    good = [f for f in exported if "error" not in f]
    bad = [f for f in exported if "error" in f]
    headline = (
        f"Exported {len(good)} {fmt.upper()} file(s) to {output_dir}"
    )
    if bad:
        headline += f"; {len(bad)} failed: " + ", ".join(
            f"{f['part']} ({f['error']})" for f in bad
        )
    extra: dict[str, Any] = {}
    if fmt != "step":
        extra["tessellation"] = tess.as_report()
    return ok(headline, files=exported, total_files=len(exported), **extra)
