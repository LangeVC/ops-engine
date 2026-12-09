Tool output for the adapter contract tests.

**Every file here is output that the pinned tool produced**, recorded in SR-015
(Betterleaks 1.10.1, OSV-Scanner 2.7.1) and read unchanged except for two things:
the scan directory of that run became `@ROOT@` (the directory of the scan copy in
a test), and the OSV files keep only the results named below. Paths were also
normalised, not only the scan directory: the OSV `source.path` of `findings.json` lost
its repository directory (`@ROOT@/package-lock.json`), the two paths of
`malicious.json` lost `tree/mal` (`@ROOT@/npm/package-lock.json`,
`@ROOT@/pypi/requirements.txt`), and `canary.json` has its file renamed from `d.txt`
to `canary.txt`. Betterleaks was run with `--redact=100`, so no file holds a matched value.

- `betterleaks/clean.json`: a tree with no secret (`bl-skip-ok`).
- `betterleaks/findings.json`: three findings, in the order the tool printed them
  (`c.txt`, `b.txt`, `a.txt`: Betterleaks does not sort). `bl-allow-defaultcfg`.
- `betterleaks/archive.json`: a member of a zip (`07_archive.zip!inner.txt`). `bl-file-zip`.
- `betterleaks/canary.json`: the canary run of the facade, one `github-pat`
  finding (`bl-ignorefile-defaultcfg`), file renamed to `canary.txt`.
- `osv-scanner/clean.json`: a repository without findings, exit 0.
- `osv-scanner/findings.json`: three scored advisories in a `package-lock.json`
  (`osv-repo-capacium__capacium-marketplace-tui`).
- `osv-scanner/malicious.json`: the two results with `MAL-` ids of `osv-tree-all`
  (npm and PyPI); the other four results were dropped.

Not covered by a recorded sample: stderr, exit codes and the non-zero cases are
written in the tests (127 and 128 follow the SR-015 measurements).
