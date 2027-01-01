import type { DashboardRun, ExecutionRun } from "@/types/domain";

type ChipColor = "success" | "error" | "warning" | "info";

/** What a run shows at a glance. Finishing is not the same as passing. */
export function runOutcome(run: { status: string; total: number; passed: number; failed: number }): { label: string; color: ChipColor } {
  switch (run.status) {
    case "queued": return { label: "Queued", color: "info" };
    case "running": return { label: "Running", color: "info" };
    case "stopped": return { label: "Stopped", color: "warning" };
    case "cancelled": return { label: "Cancelled", color: "warning" };
    case "waiting_for_input": return { label: "Waiting for input", color: "warning" };
    case "failed": return { label: "Ended early", color: "error" };
  }
  if (run.failed > 0) return { label: "Has failures", color: "error" };
  if (run.passed === 0) return { label: "No clear result", color: "warning" };
  if (run.passed < run.total) return { label: "Partly passed", color: "warning" };
  return { label: "Passed", color: "success" };
}

export function executionOutcome(run: ExecutionRun) {
  return runOutcome({ status: run.status, total: run.total_tests, passed: run.passed_tests, failed: run.failed_tests });
}

export function isRunActive(run: { status: string }) {
  return run.status === "queued" || run.status === "running";
}

/** Passed cases out of all cases in the run. Unknown until the run has cases. */
export function passPercent(run: { total: number; passed: number }) {
  return run.total > 0 ? Math.round(run.passed / run.total * 100) : null;
}

export function runPath(run: DashboardRun) {
  return run.source === "autopilot" && run.job_id
    ? `/autopilot?${new URLSearchParams({ job: run.job_id, run: run.run_id })}`
    : `/reports?${new URLSearchParams({ run: run.run_id })}`;
}
