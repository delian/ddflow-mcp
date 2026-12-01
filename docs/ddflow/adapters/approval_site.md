# ApprovalSite

`ApprovalSite.forbidden(cfg, layers, load)` reads whether chat-style approval of a
T3/review-configuration act is forbidden. It is the ambient-input port used by
`ddflow.services.approvals.harness`; the service does not read the process environment or
filesystem itself.

- `SystemApprovalSite` checks the merged approval knob, the real
  `DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3` environment variable, and every supplied layer path.
  A tightening in any layer wins. A dangling layer, an `OSError`, or a TOML parse failure
  fails closed: the report is forbidden, never unavailable/approved by default. Non-regular
  paths are skipped without being opened.
- `layers` supplies already-resolved config paths; `load` is the existing TOML reader.
  Supplying these values keeps the adapter at the bottom layer and avoids a second config
  convention.
- `ddflow.adapters.fakes.approval_site.FakeApprovalSite` implements the same contract without
  consulting ambient state. By default it follows the merged config knob; an explicit
  `result` argument overrides that knob for positive or negative cases.

Use the harness service's `site` argument to inject the fake. The discovered conformance table
in `tests/test_adapter_approval_site.py` checks the merged-knob contract for the system and
fake sites; additional regressions cover fail-closed real paths and the explicit fake override.
