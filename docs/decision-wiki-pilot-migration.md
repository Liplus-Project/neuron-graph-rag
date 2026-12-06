# Decision Wiki pilot migration

## Boundary

This pilot imports only entries enumerated by each repository-owned `Decision-Structure.md` index. By default the tool reads the mirror in each Wiki clone; `--liplus-index` and `--ntl-index` select an explicit canonical index when the mirror is behind its repository. Unclassified Wiki pages are not discovered or imported. The Wiki clones, existing search databases, and frozen feedback experiment databases remain read-only. The pilot database is a disposable, dedicated SQLite file and does not switch the source-of-truth boundary.

Each stable identity is `<repository-name>:<slug>`, so equal slugs in different repositories do not collide. Provenance retains the full page body, page SHA-256, repository, Wiki URL, source index state, and exact Wiki commit. The import accepts `supersedes`, `depends on`, `conflicts with`, `refines`, and `informs`; spaces are normalized to underscores in SQLite relation identifiers. The label `relates to` is imported as `informs`, directed from the page that writes the edge to its target. The target-first form (`` `target-slug` に **depends on** ``, bold or plain label) is read as an edge to that slug in the same repository.

Index states `active` and `evaluating` import as active. `archived` and `superseded` import as archived. A `supersedes` relation also archives its predecessor and records `superseded_by`. Duplicate identities, missing indexed pages, unknown Decision targets, multiple successors, ambiguous edge declarations, and partial publication fail closed.

## Reproduction

Run from the repository root with clean, independently acquired Wiki clones and paths that do not exist yet:

```powershell
python tools/import_decision_wikis.py `
  --liplus-wiki C:\path\to\liplus-language.wiki `
  --ntl-wiki C:\path\to\neuron-tickets-library.wiki `
  --ntl-index C:\path\to\neuron-tickets-library\docs\Decision-Structure.md `
  --database C:\path\to\pilot\decisions.sqlite `
  --export C:\path\to\pilot\decisions.export.json `
  --backup C:\path\to\pilot\decisions.backup.sqlite `
  --manifest C:\path\to\pilot\decisions.manifest.json
```

The command refuses to overwrite any output. It builds all four outputs under temporary sibling names, imports all records in one transaction, checks SQLite and judgment supersession integrity, independently exports the database twice and compares the bytes, verifies the SQLite backup, and records source commits and counts in the manifest. Only after every validation succeeds are the database, export, backup, and manifest published as one bundle. Any build or publication failure removes every temporary and newly published output, leaving no partial set.

The committed `decision-wiki-pilot-manifest.json` records the completed pilot without committing the SQLite binary, backup, export, or Wiki clones.

Later Wiki changes are applied to an existing store by the [incremental import](https://github.com/Liplus-Project/neuron-tickets-library/blob/main/docs/specifications/decision-wiki-incremental-import.md), not by re-running this pilot.
