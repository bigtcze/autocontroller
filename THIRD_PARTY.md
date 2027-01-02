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

### Agent role prompts and permissions (Oh My OpenCode Slim 3.0.9)

The prompts, permissions and tools of the `orchestrator`, `fixer`, `oracle`, `designer` and `explorer` agent roles
come from the pinned Oh My OpenCode Slim 3.0.9 package
([alvinunreal/oh-my-opencode-slim](https://github.com/alvinunreal/oh-my-opencode-slim)), licensed under the MIT
License. The package is installed unmodified as a tree (see `docs/RUNTIME.md`), and its license text is in
`licenses/oh-my-opencode-slim.txt`. The controller does not copy or adapt OMO prompt text. `agent_roles.py` holds
only the controller's own appended rules, written as OMO append prompts, and `omo_config.py` writes the controller's
enforcement and the operator's allow-listed settings.

## Bundled runtime (release assets, not in the repository)

Each release pins and attaches unmodified upstream binaries, recorded with
their versions, sources, commits and checksums in `runtime.lock.json`. The
license texts are in `licenses/`, and each installed package carries its
`LICENSE`:

- OpenCode 2.5.1 (https://github.com/anomalyco/opencode, tag `v2.5.1`):
  MIT License, Copyright (c) 2025 opencode. See `licenses/opencode.txt`.
- Engram 3.9.0 (https://github.com/Gentleman-Programming/engram, tag
  `v3.9.0`): MIT License, Copyright (c) 2026 Alan Buscaglia. See
  `licenses/engram.txt`.
- ast-grep 0.51.4 (https://github.com/ast-grep/ast-grep, tag `0.51.4`): MIT
  License, Copyright (c) 2022 Herrington Darkholme. See `licenses/ast-grep.txt`.
- Oh My OpenCode Slim 3.0.9 (npm `oh-my-opencode-slim`, https://github.com/alvinunreal/oh-my-opencode-slim, tag
  `v3.0.9`): MIT License, Copyright (c) 2025. See `licenses/oh-my-opencode-slim.txt`, byte-identical to the
  package's `LICENSE`. Its run-time files are installed as a tree (see `docs/RUNTIME.md`, "Npm package trees").
- jsonc-parser 3.3.1 (npm `jsonc-parser`, https://github.com/microsoft/node-jsonc-parser, tag `v3.3.1`): MIT
  License, Copyright (c) Microsoft. See `licenses/jsonc-parser.txt`, copied byte for byte from the package's
  `LICENSE.md`. It is installed offline inside the Oh My OpenCode Slim tree, which imports it.

No third-party binaries are committed to this repository.

## Web GUI (release archive `web/dist/`)

The compiled GUI is built once per release from the exact `web/package-lock.json` with `vite build`. Its
bundled npm dependencies (JavaScript and fonts) and their licence texts are emitted by Vite into
`web/dist/THIRD_PARTY_LICENSES.md` (`build.license` in `web/vite.config.ts`); that file is the authoritative
per-package list for the GUI. At the time of writing it covers 29 packages (`marked` 18.4.5 is the Markdown lexer for session
text), all MIT except:

- `@fontsource/inter` 5.3.2 and `@fontsource/jetbrains-mono` 5.3.1: SIL Open Font License 1.1
  (Inter: https://github.com/rsms/inter; JetBrains Mono: https://github.com/JetBrains/JetBrainsMono).
  Their OFL texts are in that same file.
- `lucide-react` 1.96.0: ISC License.
- `tslib` 2.9.1: 0BSD.

Fonts are self-hosted; the GUI loads no fonts from a remote origin. No npm license text is duplicated under
`licenses/`: the generated file already carries every text the bundle needs.

## Web service Python packages (`web-requirements.txt`, private venv)

The web service's hash-pinned FastAPI/uvicorn venv (`runtime/web-<sha12>/`, see `docs/WEB.md`) is installed
from `web-requirements.txt` only, and a release archive does not contain that venv. The packages and their
licences, read from each installed wheel's own metadata for the matching pin set:

| Package | Version | Licence |
| --- | --- | --- |
| fastapi | 0.170.4 | MIT |
| uvicorn | 0.58.0 | BSD-3-Clause |
| starlette | 1.11.2 | BSD-3-Clause |
| pydantic | 2.14.4 | MIT |
| pydantic-core | 2.50.5 | MIT |
| anyio | 4.16.0 | MIT |
| h11 | 0.16.0 | MIT |
| click | 8.5.1 | BSD-3-Clause |
| typing-extensions | 4.16.0 | PSF-2.0 |
| annotated-types | 0.8.0 | MIT |
| typing-inspection | 0.4.5 | MIT |
| idna | 3.22 | BSD-3-Clause |
| annotated-doc | 0.0.7 | MIT |
| opentelemetry-api | 1.46.2 | Apache-2.0 |

Open item: the BSD-3-Clause, Apache-2.0, MIT and PSF-2.0 licences of these wheels require their notice to
accompany redistribution. This slice does not copy them into the archive, so a release does not yet carry these
notices. They stay in each wheel's `LICENSE` on an installed machine. Shipping them is for a later slice.

## External dependencies (not bundled)

GitHub CLI and
mise are installed separately and are governed by their own licenses.
