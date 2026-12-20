# Third-party provenance

AutoController itself is licensed under the MIT License (see `LICENSE`).

## Adapted material

### `skills/github-release/SKILL.md`

Adapted from the `github-release` skill in
[github/awesome-copilot](https://github.com/github/awesome-copilot/tree/main/skills/github-release),
licensed under the MIT License:

```
MIT License

Copyright GitHub, Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### `native_agents.py` role prompts

The role prompts of the native `orchestrator`, `fixer`, `oracle`, `designer` and `explorer` agents are adapted
from the agent prompts of Oh My OpenCode Slim 3.0.5
([alvinunreal/oh-my-opencode-slim](https://github.com/alvinunreal/oh-my-opencode-slim)), licensed under the MIT
License. The license text is in `licenses/oh-my-opencode-slim.txt`. Only the prompt wording was adapted; OMO-only
tools and delegation syntax were removed.

## Bundled runtime (release assets, not in the repository)

Each release pins and attaches unmodified upstream binaries, recorded with
their versions, sources, commits and checksums in `runtime.lock.json`. The
license texts are in `licenses/`, and each installed package carries its
`LICENSE`:

- OpenCode 2.5.1 (https://github.com/anomalyco/opencode, tag `v2.5.1`):
  MIT License, Copyright (c) 2025 opencode. See `licenses/opencode.txt`.
- Engram 3.7.2 (https://github.com/Gentleman-Programming/engram, tag
  `v3.7.2`): MIT License, Copyright (c) 2026 Alan Buscaglia. See
  `licenses/engram.txt`.
- ast-grep 0.51.4 (https://github.com/ast-grep/ast-grep, tag `0.51.4`): MIT
  License, Copyright (c) 2022 Herrington Darkholme. See `licenses/ast-grep.txt`.

No third-party binaries are committed to this repository.

## Web GUI fonts (build-time, bundled into `web/dist`)

- Inter (https://github.com/rsms/inter) via `@fontsource/inter`: SIL Open Font License 1.1.
- JetBrains Mono (https://github.com/JetBrains/JetBrainsMono) via `@fontsource/jetbrains-mono`: SIL Open Font License 1.1.

Both are self-hosted; the GUI loads no fonts from a remote origin.

## External dependencies (not bundled)

GitHub CLI and
mise are installed separately and are governed by their own licenses.
