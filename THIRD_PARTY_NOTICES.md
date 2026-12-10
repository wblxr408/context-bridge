# Third-party notices

The organization promotion pipeline uses the ai-memory sanitization port. Its provenance and MIT license are included in [the capture notice](app/capture_sanitizer_NOTICES.md). The tool and error normalizers are modified ports of context-mode at revision `90af14e34bf35120c3310f7a75f54fa99d2cabba`, copyright Mert Koseoglu and contributors, distributed under [Elastic License 2.0](app/context_mode_LICENSE.txt).

The optional memory runtime uses the authors’ WikiTrace compiler and renderers and MemEvolve generation, creation, feedback and EvolveLab provider modules. The worker image includes the upstream license from the pinned revision. The distribution of each upstream project is governed by its own license. [WikiTrace](https://github.com/yukyeongleee/wikitrace/tree/dc06570f2fc69e20d36fede62128a806e35edfcd) · [MemEvolve](https://github.com/bingreeky/MemEvolve/tree/6035d5659d7a092dbfa6a87b1a32a3cee652ba54)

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
