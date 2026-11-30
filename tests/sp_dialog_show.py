"""S-p test, part 1 (High): show the REAL broker dialog and record its result.

Run ELEVATED via the gateway shell in session 1 (the broker runs High; a
Medium process showing the dialog would not test the real isolation).
Deadline 30s (minimum). No key library is touched: this calls
broker_dialog.confirm_operation directly (the exact function the broker
invokes), not a keys_* operation, so even a "confirmed" result has no side
effect. Writes <repo>/reports/sp-test-dialog-result.json
"""
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from dv import broker_dialog

OUT = str(Path(__file__).resolve().parents[1] / "reports" / "sp-test-dialog-result.json")

t0 = time.time()
res = broker_dialog.confirm_operation(
    op="keys_create",
    target_caller="sp_test",
    scopes=["gui"],
    dialog_deadline_s=30,
    caller_timeout_s=180,
)
out = {
    "confirm": res.confirm,
    "deadline_s": res.deadline_s,
    "surface": res.surface,
    "elapsed_s": round(time.time() - t0, 2),
}
with open(OUT, "w", encoding="utf-8") as f:
    json.dump(out, f, ensure_ascii=False, indent=2)
print(json.dumps(out, ensure_ascii=False))
