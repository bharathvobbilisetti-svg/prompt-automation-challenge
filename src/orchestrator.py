"""End-to-end orchestration with concurrent execution, metrics, and report export."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from src.chains.ecommerce import run_ecommerce_chain
from src.chains.medical import run_medical_chain
from src.chains.quantum import run_quantum_chain
from src.config import Settings
from src.exceptions import AutomationError
from src.schemas import (
    EcommerceAutomationAnalysis,
    ExecutionMetricsReport,
    MedicalAutomationAnalysis,
    QuantumVsAIAnalysis,
    SubmissionPackage,
    TaskExecutionMetric,
)
from src.security import safe_error_message, validate_output_directory
from src.utils.cache import ResponseCache
from src.utils.exporter import (
    export_execution_metrics,
    export_submission_package,
    render_task1_markdown,
    render_task2_markdown,
    render_task3_markdown,
    write_text_file,
)
from src.utils.metrics import MetricsCollector

logger = logging.getLogger("anits_automation.orchestrator")

TASK_METADATA: dict[int, tuple[str, str]] = {
    1: ("ecommerce_automation", "task1_ecommerce.md"),
    2: ("medical_automation", "task2_medical.md"),
    3: ("quantum_vs_ai", "task3_quantum.md"),
}

_TASK_DISPATCH: dict[int, tuple[Callable[..., Any], Callable[..., str]]] = {
    1: (run_ecommerce_chain, render_task1_markdown),
    2: (run_medical_chain, render_task2_markdown),
    3: (run_quantum_chain, render_task3_markdown),
}


@dataclass
class OrchestrationResult:
    """Aggregated outcome of running one or more challenge tasks."""

    tasks_requested: list[int]
    tasks_completed: list[int] = field(default_factory=list)
    task1: EcommerceAutomationAnalysis | None = None
    task2: MedicalAutomationAnalysis | None = None
    task3: QuantumVsAIAnalysis | None = None
    generated_files: list[Path] = field(default_factory=list)
    metrics_report: ExecutionMetricsReport | None = None
    failed_task_id: int | None = None
    error: AutomationError | None = None


def _execute_single_task(
    tid: int,
    *,
    settings: Settings,
    mock: bool,
    user_context: str | None,
    llm_override: Any | None,
    chain_override: Any | None,
    cache: ResponseCache | None,
) -> tuple[int, Any, TaskExecutionMetric, str]:
    """Execute one task chain and render its Markdown report."""
    runner_fn, renderer_fn = _TASK_DISPATCH[tid]
    result = runner_fn(
        settings,
        user_context=user_context,
        mock=mock,
        llm_override=llm_override,
        chain_override=chain_override,
        cache=cache,
    )
    md = renderer_fn(
        result.analysis,
        execution_mode=result.metric.execution_mode,
        model_name=settings.gemini_model,
    )
    return tid, result.analysis, result.metric, md


def _build_failed_metric(
    *,
    tid: int,
    task_name: str,
    settings: Settings,
    mock: bool,
    elapsed_ms: float,
    exc: AutomationError,
) -> TaskExecutionMetric:
    extra_secrets = tuple(
        s.get_secret_value().strip()
        for s in (settings.google_api_key, settings.gemini_api_key)
        if s is not None and s.get_secret_value().strip()
    )
    return TaskExecutionMetric(
        task_id=tid,
        task_name=task_name,
        model_name=settings.gemini_model,
        execution_mode="mock" if mock else "live",
        execution_duration_ms=elapsed_ms,
        token_usage=None,
        retry_count=getattr(exc, "retry_count", 0),
        api_status="mock_not_called" if mock else "failed",
        validation_status="failed",
        error_message=safe_error_message(exc, extra_secrets=extra_secrets),
    )


def _run_task_safely(
    tid: int,
    *,
    settings: Settings,
    mock: bool,
    user_context: str | None,
    llm_override: Any | None,
    chain_override: Any | None,
    cache: ResponseCache | None,
) -> tuple[int, Any, TaskExecutionMetric, str, AutomationError | None]:
    """Execute one task and capture per-task failure duration and metrics."""
    task_name, _ = TASK_METADATA[tid]
    task_start = time.perf_counter()
    try:
        _, analysis, metric, md = _execute_single_task(
            tid,
            settings=settings,
            mock=mock,
            user_context=user_context,
            llm_override=llm_override,
            chain_override=chain_override,
            cache=cache,
        )
        return tid, analysis, metric, md, None
    except AutomationError as exc:
        elapsed_ms = round((time.perf_counter() - task_start) * 1000.0, 3)
        metric = _build_failed_metric(
            tid=tid,
            task_name=task_name,
            settings=settings,
            mock=mock,
            elapsed_ms=elapsed_ms,
            exc=exc,
        )
        return tid, None, metric, "", exc
    except Exception as exc:  # noqa: BLE001 - worker boundary wraps unexpected failures cleanly
        elapsed_ms = round((time.perf_counter() - task_start) * 1000.0, 3)
        extra_secrets = tuple(
            s.get_secret_value().strip()
            for s in (settings.google_api_key, settings.gemini_api_key)
            if s is not None and s.get_secret_value().strip()
        )
        wrapped = AutomationError(
            f"Unexpected error executing task {tid} ({task_name}): "
            f"{safe_error_message(exc, extra_secrets=extra_secrets)}",
            error_code="UNEXPECTED_TASK_ERROR",
            context={"task_id": tid, "task_name": task_name},
        )
        wrapped.__cause__ = exc
        metric = _build_failed_metric(
            tid=tid,
            task_name=task_name,
            settings=settings,
            mock=mock,
            elapsed_ms=elapsed_ms,
            exc=wrapped,
        )
        return tid, None, metric, "", wrapped


def run_tasks(
    settings: Settings,
    *,
    task_ids: list[int],
    mock: bool = False,
    user_context: str | None = None,
    llm_override: Any | None = None,
    chain_overrides: dict[int, Any] | None = None,
    parallel: bool | None = None,
    cache: ResponseCache | None = None,
) -> OrchestrationResult:
    """Execute requested challenge tasks (concurrently by default), record metrics, and export reports.

    If a live API call or validation fails, this function records the failure metric,
    writes `execution_metrics.json`, and raises the underlying AutomationError without
    ever falling back to mock output.
    """
    unique_tasks = list(dict.fromkeys(task_ids))
    for tid in unique_tasks:
        if tid not in TASK_METADATA:
            raise ValueError(f"Unsupported task ID: {tid}. Expected 1, 2, or 3.")

    reports_dir = validate_output_directory(settings.reports_dir)
    use_parallel = settings.parallel_execution if parallel is None else parallel
    run_concurrently = use_parallel and len(unique_tasks) > 1
    strategy: Literal["parallel", "sequential"] = "parallel" if run_concurrently else "sequential"

    collector = MetricsCollector(execution_strategy=strategy)
    run_start = time.perf_counter()
    outcome = OrchestrationResult(tasks_requested=unique_tasks)
    overrides = chain_overrides or {}

    results_by_id: dict[int, tuple[Any, TaskExecutionMetric, str]] = {}
    errors_by_id: dict[int, AutomationError] = {}

    if run_concurrently:
        workers = min(settings.max_workers, len(unique_tasks))
        logger.info("Executing tasks %s concurrently using %d workers.", unique_tasks, workers)
        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_tid = {
                executor.submit(
                    _run_task_safely,
                    tid,
                    settings=settings,
                    mock=mock,
                    user_context=user_context,
                    llm_override=llm_override,
                    chain_override=overrides.get(tid),
                    cache=cache,
                ): tid
                for tid in unique_tasks
            }
            for future in as_completed(future_to_tid):
                tid, analysis, metric, md, err = future.result()
                collector.record(metric)
                if err is not None:
                    errors_by_id[tid] = err
                else:
                    results_by_id[tid] = (analysis, metric, md)
    else:
        for tid in unique_tasks:
            _, analysis, metric, md, err = _run_task_safely(
                tid,
                settings=settings,
                mock=mock,
                user_context=user_context,
                llm_override=llm_override,
                chain_override=overrides.get(tid),
                cache=cache,
            )
            collector.record(metric)
            if err is not None:
                errors_by_id[tid] = err
                break
            results_by_id[tid] = (analysis, metric, md)

    if errors_by_id:
        failed_tid = min(errors_by_id)
        err = errors_by_id[failed_tid]
        total_ms = (time.perf_counter() - run_start) * 1000.0
        metrics_report = collector.build_report(total_ms)
        outcome.metrics_report = metrics_report
        outcome.failed_task_id = failed_tid
        outcome.error = err
        metrics_path = export_execution_metrics(reports_dir, metrics_report)
        outcome.generated_files.append(metrics_path)
        raise err

    for tid in unique_tasks:
        _, report_filename = TASK_METADATA[tid]
        analysis, _, md = results_by_id[tid]
        if tid == 1:
            outcome.task1 = analysis
        elif tid == 2:
            outcome.task2 = analysis
        else:
            outcome.task3 = analysis
        report_path = write_text_file(reports_dir / report_filename, md)
        outcome.generated_files.append(report_path)
        outcome.tasks_completed.append(tid)
        logger.info("Exported Task %d report to %s", tid, report_path)

    total_ms = (time.perf_counter() - run_start) * 1000.0
    metrics_report = collector.build_report(total_ms)
    outcome.metrics_report = metrics_report

    metrics_path = export_execution_metrics(reports_dir, metrics_report)
    outcome.generated_files.append(metrics_path)

    package = SubmissionPackage(
        execution_mode="mock" if mock else "live",
        model_name=settings.gemini_model,
        tasks_completed=outcome.tasks_completed,
        task1_ecommerce=outcome.task1,
        task2_medical=outcome.task2,
        task3_quantum=outcome.task3,
        metrics=metrics_report,
    )
    package_path = export_submission_package(reports_dir, package)
    outcome.generated_files.append(package_path)
    return outcome
