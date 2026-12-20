# Documentation

- `README.md`: concise entry point only: purpose, overview, key capabilities,
  workflow diagram, platforms, quick start, daily-use example, docs index,
  security boundary summary, status and license. It must not duplicate detailed
  material; link to `docs/` instead. Must describe actual release status and
  limitations honestly.
- `docs/`: detailed public documentation. Each subject has one authoritative
  page: `INSTALLATION.md`, `USAGE.md`, `CONFIGURATION.md` (owns the config
  reference), `ARCHITECTURE.md` (components, operating model, enforced versus
  prompt-directed behaviour, review protocol), `MEMORY.md`, `RUNTIME.md`
  (pinned OpenCode/Engram/ast-grep runtime and its version update procedure), `SECURITY.md`,
  `OPERATIONS.md`, `TROUBLESHOOTING.md`, `DEVELOPMENT.md`, `VALIDATION.md`
  (release-readiness evidence and limitations), and `WEB.md` (the optional web
  service: install, `web` keys, security model, API, apply). `E2E_TESTING.md`,
  `ONBOARDING_TESTING.md` and `VM_TESTING.md` are linked,
  not duplicated. Public docs must be understandable without `AGENTS.md` or
  `.agents/`.
- `docs/VALIDATION.md`: release-readiness matrix — what automated tests and CI
  prove, and what is not verified against live VM/GitHub services.
- `AGENTS.md` and `.agents/*`: engineering contracts (owner-authorized changes
  only).
- `THIRD_PARTY.md`: provenance and license notices of adapted third-party
  material; `LICENSE`: MIT.
- `config.example.json`: every supported global config key default;
  `docs/CONFIGURATION.md` owns the configuration reference (global, per-project,
  release and internal keys).

Update documentation in the same PR as the behavior change. Never document
planned features as implemented; mark unknowns explicitly. No personal paths,
credentials or real runtime data in examples.
