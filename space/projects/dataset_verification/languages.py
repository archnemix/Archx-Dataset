"""File-extension -> runtime-tag inference for the relay.

Exists so a caller may omit `runtime` on a job: the relay infers it from the
file extensions in `files{}` (+ `files_variants{}`). Kept in ONE place so the
relay, the docs and the runner workflows can never drift apart silently.

The inferred tag must match what the runners advertise in RUNTIME_TAGS
(see .github/workflows/runner_*.yml) and what the manifests reference
(categories/*.yaml). If you add a language: add it here, to the runners,
to the manifests and to docs/relay-api-contract.md.
"""
import os
import collections

EXTENSION_RUNTIME = {
    ".py": "python-3.12",
    ".js": "node-22", ".mjs": "node-22", ".cjs": "node-22", ".jsx": "node-22",
    ".ts": "node-22", ".mts": "node-22", ".cts": "node-22", ".tsx": "node-22",
    ".html": "node-22", ".htm": "node-22", ".css": "node-22", ".scss": "node-22",
    ".java": "java-21",
    ".asm": "nasm",   # NASM syntax only (linux x86-64, windows win64; macOS emits x86-64 Mach-O)
    ".s": "gcc-14",    # GAS syntax (linux + macOS arm64 via gcc@14 / clang)
    ".c": "gcc-14", ".h": "gcc-14",
    ".cc": "gcc-14", ".cpp": "gcc-14", ".cxx": "gcc-14", ".hpp": "gcc-14", ".hh": "gcc-14",
    ".cs": "dotnet-8",
    ".rs": "rust-stable",
    ".go": "go-1.23",
    ".rb": "ruby-3.3",
    ".php": "php-8.3",
    ".swift": "swift-6",
    ".kt": "kotlin-2", ".kts": "kotlin-2",
}
SUPPORTED_EXTENSIONS = sorted(EXTENSION_RUNTIME)


def infer_runtime(files_map, files_variants=None):
    """Return (runtime, detail) — runtime None when inference cannot decide."""
    ext_counts = collections.Counter()
    unknown = []
    maps = [files_map or {}]
    for overlay in (files_variants or {}).values():
        if isinstance(overlay, dict):
            maps.append(overlay)
    for m in maps:
        for rel in m:
            ext = os.path.splitext(rel)[1].lower()
            if ext in EXTENSION_RUNTIME:
                ext_counts[EXTENSION_RUNTIME[ext]] += 1
            elif ext:
                unknown.append(ext)
    if not ext_counts:
        return None, {"reason": "no recognizable source file extensions",
                      "unknown_extensions": sorted(set(unknown)),
                      "supported_extensions": SUPPORTED_EXTENSIONS}
    ranked = ext_counts.most_common()
    if len(ranked) == 1:
        return ranked[0][0], {"reason": "unique match",
                              "counts": dict(ranked),
                              "unknown_extensions": sorted(set(unknown))}
    top = ranked[0][1]
    tops = [r for r in ranked if r[1] == top]
    if len(tops) == 1:
        return tops[0][0], {"reason": "majority match",
                            "counts": dict(ranked),
                            "unknown_extensions": sorted(set(unknown))}
    return None, {"reason": "ambiguous: multiple languages tied",
                  "counts": dict(ranked),
                  "unknown_extensions": sorted(set(unknown)),
                  "hint": "set \"runtime\" explicitly for mixed-language jobs"}
