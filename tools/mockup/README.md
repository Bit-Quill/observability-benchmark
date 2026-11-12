# Mock report generator

`python3 tools/mockup/build_mock_report.py` writes `mockups/report/index.html`: a self-contained mock of the final
report (no JavaScript, no external assets, light and dark mode, per-query drill-in panels via CSS `:target`).
It reads query texts from `queries/catalog/` and draws every number from a seeded model (`--seed`, default 20261106).
**All numbers are synthetic.** Needs Python 3.9+ and PyYAML; runs in about one second.
