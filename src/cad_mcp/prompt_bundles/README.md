# Prompt bundles

Prompts for the headless `llm-cad` commands (SPEC 10.5, 10.6), kept as data so
they can be reviewed and changed without touching the pipeline code.

| Bundle | Command | What it makes |
|---|---|---|
| `mountains/` | `llm-cad generate-mountain-kit` | Nine distant-mountain silhouettes, `m01`..`m09`, each as a LOD0 ridge card and a LOD1 silhouette plane (llm-cad #46, virtualrow #959) |

`generate-course` keeps its prompt in `cad_mcp/course_gen.py`: it is built per
course from the course file, so there is no fixed bundle to hold.

A bundle is a directory with:

- `kit.toml` -- kit-wide settings (licence, author, size and shape notes);
- `system.md` -- the system prompt every model call starts with;
- one `<id>.toml` recipe per model: name, region, biome, palette and a
  silhouette note.
