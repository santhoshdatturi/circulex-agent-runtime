# Agent Rules & Guidelines

Mandatory rules for all AI agents working in this repository.

## 1. Git Staging Discipline

- **Never touch the git staging area:** Never stage files (`git add`) or unstage files (`git restore --staged`, `git reset`). Leave staging completely untouched unless explicitly instructed by the user.
- **Never commit automatically.**

## 2. DRY & Code Reuse

- **Schema Inheritance:** Never duplicate fields across Pydantic models or DTOs. Inherit derived models from appropriate base schemas (`class Child(Base):`) and declare only additional fields.
- **Model Unpacking:** Prefer `**input_model.model_dump()` over manually mapping individual attributes when constructing compatible models. Use `exclude_unset`, `exclude`, or other appropriate options when necessary.
- **Shared Helpers:** Never duplicate shared utilities, helpers, or configuration logic across files. Consolidate them in dedicated shared modules.

## 3. Conventions, Architecture & Clarity

- **Think End-to-End & Follow Standards:** Design features around how they will be used in the end and how they connect across all parts of the system. Solve implementation problems using standardized approaches, official packages/SDKs, and established project conventions and rules rather than ad-hoc custom logic.
- **Runtime Boundaries:** Keep this isolated agent execution runtime decoupled from control-plane APIs; never add runtime-to-backend callbacks unless explicitly requested.
- **Architecture & Consistency:** Follow established project patterns, naming conventions, error handling, and module organization (`src/` layout). Never introduce competing architectural styles, unnecessary abstraction layers, or foreign directory structures.
- **Clarify When Confused or Contradicted:** If a requirement, file path, or instruction is ambiguous or contradicts established conventions, ask the developer before making assumptions.

## 4. Verification Discipline

- **Run Verification:** After making changes, run the project's test suite (`uv run pytest`), type checker (`uv run ty check`), linter (`uv run ruff check`), and formatter (`uv run ruff format`).
- **Zero Diagnostics:** Never declare a task complete while type-checking, linting, or tests fail due to the changes. Resolve introduced issues before completion.
- **Report Limitations:** If verification cannot run because of missing dependencies, services, configuration, or environment restrictions, explicitly report what could not be verified. Never claim checks passed without executing them.

## 5. Dependency Management Discipline

- **Always Use `uv add`:** Never edit dependency declarations in `pyproject.toml` manually. Use `uv add <package>` or `uv add --dev <package>` to manage dependencies and synchronize `uv.lock`.
- **Avoid Unnecessary Dependencies:** Prefer existing project dependencies and standard-library functionality when sufficient.
- **Respect Existing Tooling:** Use the project's established `uv`, `pytest`, `ruff`, and `ty` configurations rather than introducing competing tools.

## 6. Error Handling & Security Hygiene

- **Never Expose Secrets or Internal Infrastructure:** Never leak `.env`/secret values, credentials, internal filesystem paths, or raw stack traces in external outputs or user-facing error messages.
- **Secret & Outbound Request Hygiene:** Never hardcode credentials or secrets, and validate untrusted URLs before making outbound requests.
