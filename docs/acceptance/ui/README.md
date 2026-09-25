# UI acceptance captures

The capture command renders the real five-page `MainWindow` with the app's
stylesheet, synthetic bridge responses, and no daemon or GPU access. Run one
process per scale because Qt reads `QT_SCALE_FACTOR` when it creates the app:

```bash
for scale in 1.0 1.5 2.0; do
  QT_QPA_PLATFORM=offscreen python -m tests.ui_acceptance --scale "$scale" --out "build/ui-acceptance/$scale"
done
```

Each scale directory contains 14 PNGs, one JSON file per PNG, and
`manifest.json`. The JSON records the page, state, scale, visible text,
accessible names and descriptions, widget geometry, Qt tab sequence, and
whether an unwrapped text label is clipped. The scene inputs are synthetic;
the `confirmed_apply` scene asks for 220 W and receives 210 W from the fake
bridge so the visible receipt has to use the read-back value.

## Reviewer checklist

- Open the PNGs at all three scales. Check connected, disconnected, stale,
  partial telemetry, unsupported capability, failed apply, and confirmed apply
  for readable text and visible action receipts. Check the mode strip for
  inference active, gaming active, conflict, and degraded wording.
- Check campaign review, aborted restore, and regression images. The restore
  outcome and any withheld proposal must be visible and consistent.
- Compare each PNG with its JSON. Inspect `text_clipped`, focus order, and
  control geometry. At 200%, scrolling is acceptable; clipped active actions
  and receipts are not.
- Run `QT_QPA_PLATFORM=offscreen python -m pytest -q
  tests/test_ui_scale_acceptance.py` for the geometry and manifest checks.
- Repeat a manual session on a physical display with keyboard only, then with
  the intended assistive tool. Record display scale, screen resolution, Qt
  version, focus order, and any clipped text. The PNGs cannot establish those
  results.

This is **offscreen Qt evidence**. It does not establish an installed runtime,
physical GPU behavior, a physical display, or screen-reader operation. The
release evidence and sign-off procedure live in
[`docs/ACCEPTANCE-RADEONTUNE.md`](../../ACCEPTANCE-RADEONTUNE.md).
