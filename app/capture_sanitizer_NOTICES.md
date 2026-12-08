# Capture sanitizer provenance

`capture_sanitizer.py` retains the installed Engineering Memory service's adapted
credential patterns and shadow-span algorithm from
[akitaonrails/ai-memory sanitize.rs](https://github.com/akitaonrails/ai-memory/blob/1bd866375b01031d63db54862a133376598d3701/crates/ai-memory-core/src/sanitize.rs),
commit `1bd866375b01031d63db54862a133376598d3701`.

Copyright (c) 2026 Fabio Akita. The complete MIT license is included in
[capture_sanitizer_LICENSE.txt](capture_sanitizer_LICENSE.txt).

This Python adaptation adds bounded JSON and role handling. It recognizes known
patterns; it does not prove that arbitrary opaque or encoded secrets are absent.
No upstream service, installer, observer or model runtime is included here.
