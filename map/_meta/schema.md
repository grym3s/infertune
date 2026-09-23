# Schema — RadeonTune system map

This is the closed set of map card types and labels. Reconcile schema and
practice in the same change whenever they diverge.

## Card types

| `type` | Lives at | Carries |
|---|---|---|
| `object` | `objects/<cluster>/<slug>.md` | identity, boundary, citations, connections, first-order impact |
| `process` | `processes/<slug>.md` | input, real movement, output, citations, first-order impact |

## Required labels

- `type`: `object` or `process`
- `cluster`: required for objects
- `universe`: `live`, `leftover`, or `ghost`
- `status`: `stub`, `verified`, or `stale`
- `entity`: owning source path for objects
- `consumes` and `produces`: relative card links for processes

`verified` additionally requires `verified_at`, `branch`, and source
citations. A card without all three remains `stub` or `stale`.

## Naming

- Cards use kebab-case filenames.
- Clusters describe how an editor asks: `contracts`, `runtime`, `client`,
  and `delivery`; they do not mirror every source directory.
- `CLAUDE.md` is the authored catalog. `AGENTS.md` and `routing.md` are
  byte-identical generated twins and must not be edited independently.
- `_index.md` is generated from card frontmatter once verified cards exist.

Run `python map/_meta/rebuild.py` after changing the authored catalog or any
object-card frontmatter. Commit the regenerated twins and index together.
