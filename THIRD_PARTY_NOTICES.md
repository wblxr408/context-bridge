# Third-party notices

The organization promotion pipeline uses the ai-memory sanitization port. Its provenance and MIT license are included in [the capture notice](app/capture_sanitizer_NOTICES.md). The tool and error normalizers are modified ports of context-mode at revision `90af14e34bf35120c3310f7a75f54fa99d2cabba`, copyright Mert Koseoglu and contributors, distributed under [Elastic License 2.0](app/context_mode_LICENSE.txt).

The optional memory runtime uses the authors’ WikiTrace compiler and renderers and MemEvolve generation, creation, feedback and EvolveLab provider modules. The worker image includes the upstream license from the pinned revision. The distribution of each upstream project is governed by its own license. [WikiTrace](https://github.com/yukyeongleee/wikitrace/tree/dc06570f2fc69e20d36fede62128a806e35edfcd) · [MemEvolve](https://github.com/bingreeky/MemEvolve/tree/6035d5659d7a092dbfa6a87b1a32a3cee652ba54)

The current competition workbench uses Poppins and Roboto Mono from Google Fonts,
redistributed under SIL Open Font License 1.1. Original licenses and copyrights
are retained in `docs/POPPINS-OFL.txt` and `docs/ROBOTO-MONO-OFL.txt`.
Sources: https://github.com/google/fonts/tree/main/ofl/poppins and
https://github.com/google/fonts/tree/main/ofl/robotomono. No font design changes.

`app/workbench/BridgeDisplay.ttf` is the Fraunces variable font from
https://github.com/google/fonts/tree/main/ofl/fraunces, distributed under the
SIL Open Font License 1.1. Copyright and license are retained in
`docs/FRAUNCES-OFL.txt`. No font design modifications were made.

`app/vendor/watchdog` contains watchdog 6.0.0, distributed under Apache License 2.0.
Original license, copyright and author files are retained in
`app/vendor/watchdog-6.0.0.dist-info/`.

Copyright holders listed by the upstream package include Mickaël Schoentgen and
contributors, Thomas Amland and contributors, Google, Inc., and Yesudeep Mangalapilly.

Basic Memory, FastEmbed, ONNX Runtime and the model weights are separately installed
dependencies. Their own licenses apply; weights are not included in this repository.

Hindsight retrieval, observation, knowledge-page and reflection concepts informed
this local adaptation. This repository does not claim to distribute the complete
Hindsight service or its SDKs.

This notice does not assign a new license to the project's own or inherited
workflow materials. No repository-wide open-source license has been selected.

Listener source convergence retains adaptations from
[mksglu/context-mode](https://github.com/mksglu/context-mode/tree/90af14e34bf35120c3310f7a75f54fa99d2cabba),
revision `90af14e34bf35120c3310f7a75f54fa99d2cabba`:
`app/context_mode_tools.py`, `context_mode_scene.py`, and `context_mode_errors.py`
adapt tool normalization, direct file/task/git facts and error categories from
`src/session/extract.ts`; `app/context_mode_usage.py` adapts Codex usage parsing
from `src/adapters/codex/usage.ts`. These files are marked MODIFIED Python
adaptations and retain Elastic License 2.0 (ELv2), Copyright 2026 Mert Koseoglu
and context-mode contributors. The full license is in
[app/context_mode_LICENSE.txt](app/context_mode_LICENSE.txt).
ELv2 is source available; it is not relabeled as a permissive open-source license.
The existing listener owns events, scope, accounting and delivery; no upstream
Node server or background observer is installed by this adaptation.

`app/capture_rules.py` adapts capture-policy concepts from
[akitaonrails/ai-memory](https://github.com/akitaonrails/ai-memory/tree/1bd866375b01031d63db54862a133376598d3701),
revision `1bd866375b01031d63db54862a133376598d3701`, under the MIT license,
Copyright 2026 Fabio Akita. Its local closed fields and fnmatch rules do not
interpret arbitrary scripts or reproduce the upstream glob algebra. The full
MIT license and related sanitizer attribution remain in
[app/capture_sanitizer_LICENSE.txt](app/capture_sanitizer_LICENSE.txt) and
[app/capture_sanitizer_NOTICES.md](app/capture_sanitizer_NOTICES.md).
