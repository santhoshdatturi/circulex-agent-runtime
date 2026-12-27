from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import NoReturn

from temporalio.exceptions import ApplicationError

from runtime.schemas.temporal import PullRequestResult, TargetRepositorySpec


def build_repo_failure(
    *,
    repository_id: str,
    full_name: str,
    error_code: str,
    error_message: str,
) -> dict[str, str]:
    """Build a structured per-repository failure entry for Temporal error details."""
    return {
        "repository_id": repository_id,
        "full_name": full_name,
        "error_code": error_code,
        "error_message": error_message[:500],
    }


def build_pipeline_error(
    error_code: str,
    safe_message: str,
    *,
    internal_message: str | None = None,
    non_retryable: bool = False,
    failed_repos: list[dict[str, str]] | None = None,
    opened_prs: list[PullRequestResult] | None = None,
) -> ApplicationError:
    """Build a Temporal ApplicationError carrying structured user-safe failure details."""
    detail_payload: dict[str, object] = {
        "error_code": error_code,
        "safe_message": safe_message[:500],
        "failed_repos": failed_repos or [],
        "opened_prs": [asdict(pr) for pr in (opened_prs or [])],
    }
    return ApplicationError(
        internal_message or safe_message,
        detail_payload,
        type=error_code,
        non_retryable=non_retryable,
    )


def raise_pipeline_error(
    error_code: str,
    safe_message: str,
    *,
    internal_message: str | None = None,
    non_retryable: bool = False,
    failed_repos: list[dict[str, str]] | None = None,
    opened_prs: list[PullRequestResult] | None = None,
    cause: BaseException | None = None,
) -> NoReturn:
    """Raise a Temporal ApplicationError carrying structured user-safe failure details."""
    err = build_pipeline_error(
        error_code,
        safe_message,
        internal_message=internal_message,
        non_retryable=non_retryable,
        failed_repos=failed_repos,
        opened_prs=opened_prs,
    )
    if cause is not None:
        raise err from cause
    raise err


@asynccontextmanager
async def pipeline_step(
    error_code: str,
    safe_message: str,
    *,
    internal_prefix: str | None = None,
    non_retryable: bool = False,
    catch: tuple[type[BaseException], ...] = (Exception,),
    failed_repos: list[dict[str, str]] | None = None,
    opened_prs: list[PullRequestResult] | None = None,
) -> AsyncGenerator[None]:
    """Convert non-ApplicationError failures in a pipeline step into structured errors."""
    try:
        yield
    except ApplicationError:
        raise
    except catch as exc:
        internal_message = (
            f"{internal_prefix}: {exc}"
            if internal_prefix
            else f"{safe_message} ({exc})"
        )
        raise_pipeline_error(
            error_code,
            safe_message,
            internal_message=internal_message,
            non_retryable=non_retryable,
            failed_repos=failed_repos,
            opened_prs=opened_prs,
            cause=exc,
        )


@asynccontextmanager
async def repo_pipeline_step(
    error_code: str,
    safe_message: str,
    *,
    full_name: str,
    repository_id: str = "",
    internal_prefix: str | None = None,
    non_retryable: bool = False,
    catch: tuple[type[BaseException], ...] = (Exception,),
    opened_prs: list[PullRequestResult] | None = None,
) -> AsyncGenerator[None]:
    """Wrap a repository-scoped step so failures record per-repository error details."""
    async with pipeline_step(
        error_code,
        safe_message,
        internal_prefix=internal_prefix,
        non_retryable=non_retryable,
        catch=catch,
        failed_repos=[
            build_repo_failure(
                repository_id=repository_id,
                full_name=full_name,
                error_code=error_code,
                error_message=safe_message,
            )
        ],
        opened_prs=opened_prs,
    ):
        yield


def build_repo_failures_from_names(
    repo_names: list[str],
    *,
    repo_by_name: dict[str, TargetRepositorySpec],
    error_code: str,
    message_for_repo: str,
) -> list[dict[str, str]]:
    """Map failing repository full names into structured per-repository failure records."""
    entries: list[dict[str, str]] = []
    for full_name in repo_names:
        spec = repo_by_name.get(full_name)
        if spec is None:
            continue
        entries.append(
            build_repo_failure(
                repository_id=spec.repository_id,
                full_name=spec.full_name,
                error_code=error_code,
                error_message=message_for_repo.format(repo=spec.full_name),
            )
        )
    return entries
