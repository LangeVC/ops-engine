Sample tool output for the adapter contract tests.

**These samples were written by hand. No scanner produced them.**

- `betterleaks/`: shaped after `report/finding.go` and `report/json.go` of
  v1.10.1. The secret values are placeholders.
- `osv-scanner/`: shaped after the output documentation. The two stderr and
  exit code cases (127, 128) follow the measurement of 2.5.1 recorded in
  `tests/test_osv_gate_step.py`. Advisory ids are invented.

`@ROOT@` stands for the directory of the scan copy. Replace these files with
output of the pinned versions when SR-015 runs them.

`betterleaks/canary.json` is the exception: it is the output of a real
Betterleaks 1.10.1 run with the default rules (SR-015, `bl-ignorefile-defaultcfg`),
with the scan path replaced by `@ROOT@/canary.txt`. It is what the canary run of
the facade must produce.
