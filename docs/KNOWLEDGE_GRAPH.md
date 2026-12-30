# SPDX-License-Identifier: GPL-3.0-only

# Hierarchical AI knowledge graph

The Knowledge Graph page uses a lazy, hierarchical view instead of rendering a flat SVG containing hundreds or thousands of file nodes.

## Structure

- Level 0: a catalog root.
- Level 1: AI-generated semantic categories.
- Level 2: AI-generated subcategories.
- Leaves: media files linked to a subcategory.

Kuzu stores the group nodes and their relationships. Media records remain authoritative in SQLite; the hierarchy stores their Kuzu media IDs and display metadata.

## AI construction

The builder uses the configured Ollama text model. It classifies completed, present, non-hidden, non-adult media in batches of 32 using filename, parent folder, description, tags, detected objects, EXIF date, transcript, and OCR text. Model output is validated against the batch IDs. Missing or malformed assignments fall back to tags, scene, or folder metadata so a failed JSON response cannot silently drop a file from the graph.

Within each batch, Kuzu media nodes and group edges are written with bulk `UNWIND` queries rather than per-file requests. Existing category names are supplied to later batches to reduce duplicate groups.\n\nThe durable `knowledge_graph_build_state` row records totals, processed items, the current catalog, the last processed media ID, the selected model, and the build mode. The worker checks for a stop request between AI batches. A stopped or interrupted run can resume from its last committed batch.

## Operations

- **Build AI graph**: rebuild the hierarchy for active catalogs. Disabled/hidden catalog branches are preserved.
- **Add new files**: incremental mode. Existing file links are skipped; new completed media are classified and added to matching groups.
- **Continue**: resume a stopped or interrupted build.
- **Stop**: stop at the next batch boundary; the current AI request is allowed to finish.
- **Clean old nodes**: compare Kuzu media/catalog/AI-group nodes with SQLite records and remove orphaned graph data.

Original photos and videos are never deleted by graph cleanup.

## Scalability

The API returns only the current branch, defaulting to 48 child groups or files per request. It does not construct an all-library node/edge payload. Opening a group requests that group's children and its first page of media only.


## Removing the legacy flat graph

The graph page has two separate cleanup actions:

- **Remove legacy flat graph** deletes old Topic, CatalogNode, EventNode, GroupNode, DateNode, PlaceNode, and ObjectNode records and their legacy relationships. Media nodes that are not referenced by the AI hierarchy are deleted too.
- **Clean orphaned nodes** removes graph records that no longer have corresponding SQLite media/catalog records.

The legacy cleanup deliberately preserves AICluster nodes, their hierarchy edges, and Media nodes already linked to the hierarchy. It never deletes source files. Stop an active AI build before cleanup.


## Kuzu 0.11+ database path migration

Kuzu 0.11 switched from a directory-based database to a single database file. GraphSieve
continues to accept the configured `kuzu_path` as a file path (the extension is optional).

At startup, if the configured path is an empty directory left by an earlier release,
GraphSieve removes only that empty directory and opens the same path as a Kuzu database file.
A non-empty directory is never deleted or moved: GraphSieve preserves it and opens a sibling
`.kuzu` file (or a versioned sibling if that path is already a directory). System settings
show the selected database file and a warning that legacy directory data was preserved.
The old database can be exported with the Kuzu version that created it and imported into a
new database using Kuzu's `EXPORT DATABASE` / `IMPORT DATABASE` commands, or the AI graph
can be rebuilt from the authoritative SQLite media/catalog data.
