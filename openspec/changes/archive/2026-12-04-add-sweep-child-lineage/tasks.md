## 1. Lineage

- [x] 1.1 `prepare_sweep(parent=...)` forwarded to each new child's `initialize_run`; `preview_sweep` accepts it
- [x] 1.2 Verify: `pytest tests/test_prepare.py` (every new child's manifest records the parent)
