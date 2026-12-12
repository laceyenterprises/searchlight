# SLPRAC-02 — Export verified topic briefs to a knowledge base

`sew topic export --run R --format kb --out DIR` writes a topic index and
cluster pages offline. Each answer sentence carries provenance tags drawn
from its cited sources. A configurable schema sets YAML fields, tags and
the provenance format. New briefs record the number of arms and the frozen
freshness window for export.

`--merge` keeps manual text and hand-added sections. It summarizes changes
from the previous brief when available and leaves a repeated export intact.
Generated questions and section headings stay within the managed body, and
leading tildes in brief text render literally. Export validates question
fields and reports missing or symbolic-link run directories.
Private exports stay outside git work trees, refuse symbolic links and
write owner-only files.
