"""Repository dependency graph (NetworkX, optionally mirrored into Neo4j).

Edge direction: ``A -> B`` means file A imports file B. Migration therefore
runs in *reverse* topological order: leaf files (which import nothing local)
are migrated first, then the files that depend on them, and so on.
"""

from __future__ import annotations

import logging
import posixpath
from dataclasses import dataclass, field
from pathlib import Path

import networkx as nx

from .parser import FileInfo, ImportRef, iter_source_files, parse_source

log = logging.getLogger(__name__)

JS_RESOLVE_SUFFIXES = ["", ".js", ".mjs", ".cjs", ".jsx", "/index.js", "/index.mjs"]


@dataclass
class RepoIndex:
    root: Path
    files: dict[str, FileInfo] = field(default_factory=dict)
    graph: nx.DiGraph = field(default_factory=nx.DiGraph)
    # (importer, ImportRef) -> resolved local path
    resolved: dict[tuple[str, int], str] = field(default_factory=dict)

    # ------------------------------------------------------------- building
    @classmethod
    def build(cls, root: str | Path, language: str | None = None) -> "RepoIndex":
        index = cls(root=Path(root).resolve())
        for rel, lang in iter_source_files(index.root, language):
            source = (index.root / rel).read_bytes()
            index.files[rel] = parse_source(rel, source, lang)
            index.graph.add_node(rel)
        for rel, info in index.files.items():
            for ref in info.imports:
                for target in index.resolve_import(rel, ref):
                    if target != rel:
                        index.graph.add_edge(rel, target, line=ref.line)
                        index.resolved[(rel, ref.line)] = target
        log.info("Indexed %d files, %d dependency edges", len(index.files), index.graph.number_of_edges())
        return index

    def refresh_file(self, rel: str) -> None:
        """Re-parse one file after modification (edges are left unchanged)."""
        info = self.files[rel]
        self.files[rel] = parse_source(rel, (self.root / rel).read_bytes(), info.language)

    # ----------------------------------------------------------- resolution
    def resolve_import(self, importer: str, ref: ImportRef) -> list[str]:
        lang = self.files[importer].language
        return self._resolve_js(importer, ref) if lang == "javascript" else self._resolve_py(importer, ref)

    def _py_module_file(self, parts: list[str]) -> str | None:
        if not parts:
            return None
        base = "/".join(parts)
        for candidate in (f"{base}.py", f"{base}/__init__.py"):
            if candidate in self.files:
                return candidate
        return None

    def _resolve_py(self, importer: str, ref: ImportRef) -> list[str]:
        importer_dir = [p for p in posixpath.dirname(importer).split("/") if p]
        mod_parts = [p for p in ref.module.split(".") if p]
        if ref.level:
            base_candidates = [importer_dir[: len(importer_dir) - (ref.level - 1)] if ref.level > 1 else importer_dir]
        else:
            # absolute import, Python 2 implicit-relative import, or src/ layout
            base_candidates = [[], importer_dir, ["src"]]
        results: list[str] = []
        for base in base_candidates:
            module_file = self._py_module_file(base + mod_parts)
            # `from pkg import submodule` depends on pkg/submodule.py too
            for name in ref.names:
                if name != "*" and (sub := self._py_module_file(base + mod_parts + [name])):
                    results.append(sub)
            if module_file and not (module_file.endswith("__init__.py") and results):
                results.append(module_file)
            if results:
                break
        return list(dict.fromkeys(results))

    def _resolve_js(self, importer: str, ref: ImportRef) -> list[str]:
        if not ref.module.startswith("."):
            return []  # external package
        joined = posixpath.normpath(posixpath.join(posixpath.dirname(importer), ref.module))
        for suffix in JS_RESOLVE_SUFFIXES:
            if (candidate := joined + suffix) in self.files:
                return [candidate]
        return []

    # ------------------------------------------------------------- queries
    def dependencies(self, rel: str) -> list[str]:
        return list(self.graph.successors(rel))

    def dependents(self, rel: str) -> list[str]:
        return list(self.graph.predecessors(rel))

    def migration_layers(self, files: list[str] | None = None) -> list[list[str]]:
        """Group files into layers so every file comes after its dependencies.

        Import cycles are collapsed into strongly connected components, which
        are migrated together in the same layer.
        """
        sub = self.graph.subgraph(files) if files is not None else self.graph
        condensed = nx.condensation(sub)
        # reverse edges so dependencies (leaves) come first
        generations = nx.topological_generations(condensed.reverse(copy=True))
        layers = []
        for gen in generations:
            members = sorted(f for scc in gen for f in condensed.nodes[scc]["members"])
            layers.append(members)
        return layers

    def summary(self) -> dict:
        return {
            "files": len(self.files),
            "edges": self.graph.number_of_edges(),
            "cycles": sum(1 for c in nx.strongly_connected_components(self.graph) if len(c) > 1),
            "test_files": sum(1 for f in self.files.values() if f.is_test),
            "syntax_errors": sum(1 for f in self.files.values() if f.has_syntax_error),
        }

    # ---------------------------------------------------------------- neo4j
    def sync_to_neo4j(self, uri: str, user: str, password: str, project: str) -> None:
        """Mirror files, symbols and IMPORTS/DEFINES edges into Neo4j."""
        from neo4j import GraphDatabase

        with GraphDatabase.driver(uri, auth=(user, password)) as driver, driver.session() as session:
            session.run("MATCH (n {project: $p}) DETACH DELETE n", p=project)
            session.run(
                """
                UNWIND $files AS f
                MERGE (file:File {project: $p, path: f.path})
                SET file.language = f.language, file.loc = f.loc, file.is_test = f.is_test
                WITH file, f UNWIND f.symbols AS s
                MERGE (sym:Symbol {project: $p, id: f.path + '::' + s.qname})
                SET sym.name = s.name, sym.kind = s.kind, sym.signature = s.signature, sym.line = s.line
                MERGE (file)-[:DEFINES]->(sym)
                """,
                p=project,
                files=[
                    {
                        "path": info.path, "language": info.language, "loc": info.loc, "is_test": info.is_test,
                        "symbols": [{"qname": s.qualified_name, "name": s.name, "kind": s.kind,
                                     "signature": s.signature, "line": s.start_line} for s in info.symbols],
                    }
                    for info in self.files.values()
                ],
            )
            session.run(
                """
                UNWIND $edges AS e
                MATCH (a:File {project: $p, path: e.src}), (b:File {project: $p, path: e.dst})
                MERGE (a)-[:IMPORTS]->(b)
                """,
                p=project,
                edges=[{"src": a, "dst": b} for a, b in self.graph.edges],
            )
        log.info("Synced dependency graph to Neo4j project %r", project)
