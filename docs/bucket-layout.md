# Archnemix Bucket Layout (private) — canonical folder taxonomy

Bucket: `hf://buckets/<namespace>/<bucket>` — set as `ARCHNEMIX_BUCKET` **only** in the
`upload_verified` workflow's environment. Private until explicitly released.

Rules:
- 3–4 levels deep; category folder = `Main/Sub[/SubSub]/<area>/<name>.json` batches.
- Lowercase, `_` separated, no spaces, ASCII.
- Each batch folder carries a `_MANIFEST.json` (sibling of samples — never inside a
  receipt) with counts + hashes + verifier version + license summary.
- Never store raw source that includes absolute paths or machine identifiers.
- Everything here is non-public; public release = a promotion workflow that copies
  curated slices into a public dataset repo (future work, explicit owner approval).

```
Textual/
├── coding/
│   └── <Language>/                       # Python, JavaScript, Java, Rust, C, C++, C#, Assembly, …
│       ├── third_party_full_projects/    # fully built OSS projects, per project
│       │   └── <project_slug>/
│       │       ├── _MANIFEST.json
│       │       └── <batch_id>.jsonl
│       ├── custom_projects/
│       ├── standard_library/             # standardlibrary_1.json …
│       ├── third_party_libraries/        # one folder per library @ version
│       │   └── <library>_<version>/
│       └── …                             # as categories emerge; registry is source of truth
├── creative_writing/
│   ├── public_domain_books/<country>/<lang>/<author>__<title>/
│   └── original_fiction/
├── reasoning/
│   ├── problem_to_solution/
│   ├── hypothesis_to_evidence/
│   └── deduction/
├── novelty/
└── knowledge/
    ├── encyclopedic/
    └── instructional/
Math/
├── olympiad/
├── applied/
└── proofs/
Image/
├── classification/
├── generation/
├── captioning/
└── editing/
Video/
├── generation/
├── analysis/
└── understanding/
Audio/
├── tts/
├── stt/
└── music/
OCR/
├── pdf/
├── image/
└── other_formats/
_staging/                                 # optional cold slices not yet curated (same privacy rules)
```

The authoritative registry lives in the repo (`categories/registry.yaml` — next
milestone); this file is the human-readable map and the target of `hf_sync.py` paths.
Scripts must **create** missing folders, never rename/move existing ones.
