import { useEffect, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useNavigate, useSearchParams } from "react-router-dom";
import { AxiosError } from "axios";
import {
  Alert,
  Box,
  Button,
  Card,
  CardActionArea,
  CardContent,
  Chip,
  Divider,
  FormControl,
  IconButton,
  InputLabel,
  LinearProgress,
  MenuItem,
  Select,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Grid from "@mui/material/Grid2";
import DownloadOutlinedIcon from "@mui/icons-material/DownloadOutlined";
import ReplayOutlinedIcon from "@mui/icons-material/ReplayOutlined";
import SearchOutlinedIcon from "@mui/icons-material/SearchOutlined";
import TimelineOutlinedIcon from "@mui/icons-material/TimelineOutlined";
import RefreshOutlinedIcon from "@mui/icons-material/RefreshOutlined";
import VisibilityOutlinedIcon from "@mui/icons-material/VisibilityOutlined";
import { apiClient } from "@/services/apiClient";
import { dashboardApi, executionPlansApi, executionsApi, defectsApi, uploadsApi } from "@/services/api";
import { useSelectedProject } from "@/hooks/useSelectedProject";
import LoadFailedAlert from "@/components/LoadFailedAlert";
import PageHeader from "@/components/PageHeader";
import ProjectDefects from "@/components/ProjectDefects";
import DefectIssue from "@/components/DefectIssue";
import DefectLogDialog, { DefectSubmission } from "@/components/DefectLogDialog";
import { usePhoneName } from "@/hooks/useLaptops";
import { caseOutcome, executionOutcome, isRunActive, passPercent, runOutcome, runPath } from "@/utils/runs";
import type { ExecutionResult, ExecutionRun } from "@/types/domain";

type PhoneName = ReturnType<typeof usePhoneName>;

type RunFilter = "all" | ExecutionRun["status"];
type ResultFilter = "all" | ExecutionResult["status"];
type LatestAutopilotJob = { job_id: string; filename: string; status: string };
type AutopilotSmokeExecution = {
  execution_id: string;
  job_id: string;
  status: "passed" | "failed" | "blocked";
  provider: string;
  device_name: string;
  created_at: string;
  duration_seconds: number;
  screenshot_asset_id?: string | null;
  page_source_asset_id?: string | null;
};

type AutopilotRun = {
  run_id: string;
  job_id: string;
  iteration: number;
  status: "queued" | "running" | "completed" | "failed" | "stopped" | "waiting_for_input";
  provider: string;
  device_name: string;
  started_at: string;
  finished_at?: string | null;
  selected_count: number;
  executed_count: number;
  passed_count: number;
  failed_count: number;
  blocked_count: number;
  error?: string | null;
};
type AutopilotRunHistory = { iterations: AutopilotRun[]; total: number };

const AUTOPILOT_RUNS_SHOWN = 10;

function autopilotRunCounts(run: AutopilotRun) {
  return {
    status: run.status, total: run.selected_count, passed: run.passed_count, failed: run.failed_count,
    blocked: run.blocked_count,
    notRun: Math.max(0, run.selected_count - run.passed_count - run.failed_count - run.blocked_count),
  };
}

function autopilotRunDuration(run: AutopilotRun) {
  if (!run.finished_at) return null;
  return durationLabel(Math.max(0, new Date(run.finished_at).getTime() - new Date(run.started_at).getTime()));
}

function ledgerDetails(result: ExecutionResult): string | null {
  const raw = result.evidence?.ledger;
  if (!raw || typeof raw !== "object") return null;
  const ledger = raw as Record<string, unknown>;
  const details = [
    typeof ledger.source_record === "string" ? `Ledger record ${ledger.source_record}` : null,
    typeof ledger.decision === "string" ? ledger.decision : null,
    typeof ledger.posted_count === "number" ? `${ledger.posted_count} postings` : null,
    typeof ledger.amount_minor === "number" && typeof ledger.currency === "string"
      ? `${ledger.amount_minor} minor units ${ledger.currency}` : null,
  ];
  return details.filter(Boolean).join(" · ") || null;
}

function resultColor(status: string): "success" | "error" | "warning" | "info" | "default" {
  if (status === "passed") return "success";
  if (status === "failed") return "error";
  if (status === "blocked") return "warning";
  if (status === "pending") return "info";
  return "default";
}

function displayStatus(value: string) {
  return value.replace(/[_-]+/g, " ").replace(/\b\w/g, (character) => character.toUpperCase());
}

function targetLabel(run: ExecutionRun, phoneName: PhoneName) {
  if (run.provider === "manual") return "Run by a person";
  const targetKind = run.target_kind || "web";
  if (targetKind === "android") return `Android · ${phoneName(run.provider, run.device_name) || "device"}${run.platform_version ? ` · ${run.platform_version}` : ""}`;
  if (targetKind === "ios") return `iOS · ${run.device_name || "device"}${run.platform_version ? ` · ${run.platform_version}` : ""}`;
  return `Web · ${run.base_url || "target unavailable"}`;
}

function providerLabel(run: ExecutionRun) {
  return run.provider || (run.target_kind === "web" ? "playwright" : run.browser) || "provider unavailable";
}

function runDate(run: ExecutionRun) {
  return new Date(run.completed_at || run.started_at || run.created_at).toLocaleString();
}

function durationLabel(durationMs: number | null | undefined) {
  if (durationMs === null || durationMs === undefined) return "Duration unavailable";
  if (durationMs < 1000) return `${durationMs} ms`;
  const seconds = durationMs / 1000;
  return seconds < 60 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
}

function runDuration(run: ExecutionRun) {
  if (!run.started_at) return "Duration unavailable";
  const end = run.completed_at ? new Date(run.completed_at).getTime() : new Date(run.created_at).getTime();
  const start = new Date(run.started_at).getTime();
  return durationLabel(Math.max(0, end - start));
}

function evidenceIds(run: ExecutionRun) {
  const ids = new Set<string>();
  run.results.forEach((result) => {
    [result.evidence?.screenshot_asset_id, result.evidence?.page_source_asset_id].forEach((value) => {
      if (typeof value === "string" && value) ids.add(value);
    });
  });
  return [...ids];
}

function defectEvidenceLabels(result: ExecutionResult) {
  const evidence = result.evidence;
  if (!evidence) return [];
  const labels: string[] = [];
  if (typeof evidence.screenshot_asset_id === "string" && evidence.screenshot_asset_id) labels.push("Screenshot");
  if (typeof evidence.page_source_asset_id === "string" && evidence.page_source_asset_id) labels.push("UI hierarchy");
  if (typeof evidence.video_asset_id === "string" && evidence.video_asset_id) labels.push("Video");
  if (Array.isArray(evidence.evidence_assets)) {
    evidence.evidence_assets.forEach((asset) => {
      if (asset && typeof asset === "object" && typeof (asset as Record<string, unknown>).kind === "string") {
        const kind = String((asset as Record<string, unknown>).kind);
        const label = kind === "page_source" ? "UI hierarchy" : kind[0]?.toUpperCase() + kind.slice(1);
        if (label && !labels.includes(label)) labels.push(label);
      }
    });
  }
  return labels;
}

function defaultDefectDescription(run: ExecutionRun, result: ExecutionResult, phoneName: PhoneName) {
  const evidence = defectEvidenceLabels(result);
  return [
    `Observed failure in ${result.test_case_key}: ${result.scenario}`,
    `Failure: ${result.error_message || "The execution runner returned a failed status without a message."}`,
    `Target: ${targetLabel(run, phoneName)}`,
    `Provider: ${providerLabel(run)}`,
    `Run: ${run.name || "Untitled run"} · ${runDate(run)}`,
    `Duration: ${durationLabel(result.duration_ms)}`,
    `Evidence captured: ${evidence.length ? evidence.join(", ") : "None"}.`,
  ].join("\n");
}

function resultCounts(run: ExecutionRun) {
  const results = run.results ?? [];
  const fromResults = {
    passed: results.filter((result) => result.status === "passed").length,
    failed: results.filter((result) => result.status === "failed").length,
    blocked: results.filter((result) => result.status === "blocked").length,
    skipped: results.filter((result) => result.status === "skipped").length,
    pending: results.filter((result) => result.status === "pending").length,
  };
  const total = Math.max(run.total_tests || 0, results.length);
  if (!results.length) {
    const accounted = (run.passed_tests || 0) + (run.failed_tests || 0) + (run.blocked_tests || 0);
    return { total, passed: run.passed_tests || 0, failed: run.failed_tests || 0, blocked: run.blocked_tests || 0, skipped: 0, pending: Math.max(0, total - accounted) };
  }
  const accounted = fromResults.passed + fromResults.failed + fromResults.blocked + fromResults.skipped + fromResults.pending;
  return { total, ...fromResults, pending: fromResults.pending + Math.max(0, total - accounted) };
}

function OverviewCount({ color, label, value }: { color: string; label: string; value: number }) {
  return <Stack direction="row" spacing={1} alignItems="center" justifyContent="space-between"><Stack direction="row" spacing={0.75} alignItems="center"><Box sx={{ width: 9, height: 9, borderRadius: "50%", bgcolor: color }} /><Typography variant="body2">{label}</Typography></Stack><Typography variant="body2" fontWeight={800}>{value}</Typography></Stack>;
}

function RunOverview({ run, counts }: { run: ExecutionRun; counts: ReturnType<typeof resultCounts> }) {
  const phoneName = usePhoneName();
  const total = Math.max(counts.total, 1);
  const passedStop = counts.passed / total * 100;
  const failedStop = passedStop + counts.failed / total * 100;
  const blockedStop = failedStop + counts.blocked / total * 100;
  const skippedStop = blockedStop + counts.skipped / total * 100;
  const background = `conic-gradient(var(--design-healthy) 0% ${passedStop}%, var(--design-attention) ${passedStop}% ${failedStop}%, var(--design-warning) ${failedStop}% ${blockedStop}%, var(--design-neutral) ${blockedStop}% ${skippedStop}%, var(--design-border) ${skippedStop}% 100%)`;
  return <Card variant="outlined" sx={{ height: "100%" }}>
    <CardContent>
      <Stack direction="row" justifyContent="space-between" alignItems="center"><Typography variant="h6" fontWeight={800}>Run overview</Typography><Chip size="small" {...executionOutcome(run)} /></Stack>
      <Box sx={{ width: 164, height: 164, borderRadius: "50%", background, position: "relative", mx: "auto", my: 2.25, display: "grid", placeItems: "center" }} aria-label={`${counts.passed} passed, ${counts.failed} failed, ${counts.blocked} blocked, ${counts.pending} pending`}>
        <Box sx={{ width: 112, height: 112, borderRadius: "50%", bgcolor: "background.paper", display: "grid", placeItems: "center", alignContent: "center" }}><Typography variant="h4" fontWeight={800}>{counts.total}</Typography><Typography variant="caption" color="text.secondary">tests</Typography></Box>
      </Box>
      <Stack spacing={0.9}><OverviewCount color="var(--design-healthy)" label="Passed" value={counts.passed} /><OverviewCount color="var(--design-attention)" label="Failed" value={counts.failed} /><OverviewCount color="var(--design-warning)" label="Blocked" value={counts.blocked} /><OverviewCount color="var(--design-neutral)" label="Skipped / pending" value={counts.skipped + counts.pending} /></Stack>
      <Divider sx={{ my: 2 }} />
      <Stack spacing={1.25}><Box><Typography variant="caption" color="text.secondary">Target</Typography><Typography variant="body2" fontWeight={700}>{targetLabel(run, phoneName)}</Typography></Box><Box><Typography variant="caption" color="text.secondary">Provider</Typography><Typography variant="body2" fontWeight={700}>{providerLabel(run)}</Typography></Box><Box><Typography variant="caption" color="text.secondary">Started</Typography><Typography variant="body2" fontWeight={700}>{run.started_at ? new Date(run.started_at).toLocaleString() : "Not started"}</Typography></Box><Box><Typography variant="caption" color="text.secondary">Duration</Typography><Typography variant="body2" fontWeight={700}>{runDuration(run)}</Typography></Box></Stack>
      <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 2 }}>Pass rate is calculated as passed tests ÷ total tests. Pending and blocked cases remain visible until conclusive evidence is available.</Typography>
    </CardContent>
  </Card>;
}

export default function TestReportsPage() {
  const { selectedProjectId } = useSelectedProject();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const queryClient = useQueryClient();
  const phoneName = usePhoneName();
  // Until a person picks a run, the totals are those of the newest run, as on the Dashboard.
  const [runPicked, setRunPicked] = useState(Boolean(searchParams.get("run")));
  const [selectedRunId, setSelectedRunId] = useState(searchParams.get("run") || "");
  const [runSearch, setRunSearch] = useState("");
  const [runFilter, setRunFilter] = useState<RunFilter>("all");
  const [resultSearch, setResultSearch] = useState("");
  const [resultFilter, setResultFilter] = useState<ResultFilter>(caseOutcome(searchParams.get("outcome")));
  const [downloadError, setDownloadError] = useState("");
  const [defectTarget, setDefectTarget] = useState<{ run: ExecutionRun; result: ExecutionResult } | null>(null);
  const [defectError, setDefectError] = useState("");
  const [ledgerError, setLedgerError] = useState("");

  const summary = useQuery({
    queryKey: ["dashboard", selectedProjectId],
    queryFn: () => dashboardApi.summary(selectedProjectId!).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
    refetchInterval: (query) => query.state.data?.recent_activity.some(isRunActive) ? 10_000 : false,
  });
  const runs = useQuery({
    queryKey: ["executions", selectedProjectId],
    queryFn: () => executionsApi.list(selectedProjectId!).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
    refetchInterval: (query) => query.state.data?.some((run) => ["queued", "running"].includes(run.status)) ? 4000 : false,
  });
  const latestAutopilotJob = useQuery({
    queryKey: ["autopilot-latest-job", selectedProjectId],
    queryFn: () => apiClient.get<LatestAutopilotJob | null>("/autopilot/jobs/latest").then((response) => response.data),
    enabled: Boolean(selectedProjectId),
  });
  const autopilotExecutions = useQuery({
    queryKey: ["autopilot-executions", latestAutopilotJob.data?.job_id],
    queryFn: () => apiClient.get<AutopilotSmokeExecution[]>(`/autopilot/${latestAutopilotJob.data!.job_id}/executions`).then((response) => response.data),
    enabled: Boolean(latestAutopilotJob.data?.job_id),
  });
  const autopilotRuns = useQuery({
    queryKey: ["autopilot-suite-history", latestAutopilotJob.data?.job_id, "reports"],
    queryFn: () => apiClient.get<AutopilotRunHistory>(`/autopilot/${latestAutopilotJob.data!.job_id}/suite/history`, {
      params: { limit: AUTOPILOT_RUNS_SHOWN },
    }).then((response) => response.data),
    enabled: Boolean(latestAutopilotJob.data?.job_id),
    refetchInterval: (query) => query.state.data?.iterations.some(isRunActive) ? 10_000 : false,
  });
  const importLedger = useMutation({
    mutationFn: async ({ resultId, file }: { resultId: string; file: File }) => {
      if (file.size > 64_000) throw new Error("Select a signed ledger JSON file under 64 KB.");
      const data: unknown = JSON.parse(await file.text());
      if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("The ledger file must contain one signed JSON record.");
      await executionsApi.importLedgerEvidence(resultId, data as Record<string, unknown>);
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["executions", selectedProjectId] });
      void queryClient.invalidateQueries({ queryKey: ["dashboard", selectedProjectId] });
    },
    onError: (reason: unknown) => {
      const detail = (reason as AxiosError<{ detail?: unknown }>)?.response?.data?.detail;
      setLedgerError(typeof detail === "string" ? detail
        : detail ? "The ledger file does not match the signed evidence format."
          : reason instanceof Error ? reason.message : "Ledger evidence could not be imported.");
    },
  });

  const filteredRuns = useMemo(() => {
    const search = runSearch.trim().toLowerCase();
    return [...(runs.data ?? [])]
      .filter((run) => runFilter === "all" || run.status === runFilter)
      .filter((run) => !search || `${run.name} ${targetLabel(run, phoneName)} ${providerLabel(run)}`.toLowerCase().includes(search))
      .sort((left, right) => new Date(right.completed_at || right.started_at || right.created_at).getTime() - new Date(left.completed_at || left.started_at || left.created_at).getTime());
  }, [runFilter, runSearch, runs.data, phoneName]);

  const selectedRun = useMemo(() => (runs.data ?? []).find((run) => run.id === selectedRunId) ?? null, [runs.data, selectedRunId]);
  const selectedCounts = useMemo(() => selectedRun ? resultCounts(selectedRun) : null, [selectedRun]);
  const selectedResults = useMemo(() => {
    if (!selectedRun) return [];
    const search = resultSearch.trim().toLowerCase();
    return selectedRun.results.filter((result) => {
      const matchesFilter = resultFilter === "all" || result.status === resultFilter;
      const matchesSearch = !search || `${result.test_case_key} ${result.scenario} ${result.error_message || ""}`.toLowerCase().includes(search);
      return matchesFilter && matchesSearch;
    });
  }, [resultFilter, resultSearch, selectedRun]);

  useEffect(() => {
    const queryRun = searchParams.get("run");
    if (queryRun && queryRun !== selectedRunId) {
      setSelectedRunId(queryRun);
      setRunPicked(true);
    }
  }, [searchParams, selectedRunId]);

  useEffect(() => {
    if (!runs.data?.length) return;
    if (!selectedRunId || !runs.data.some((run) => run.id === selectedRunId)) {
      const latest = [...runs.data].sort((left, right) => new Date(right.completed_at || right.started_at || right.created_at).getTime() - new Date(left.completed_at || left.started_at || left.created_at).getTime())[0];
      setSelectedRunId(latest.id);
      setRunPicked(false);
      if (selectedRunId) setSearchParams({}, { replace: true });
    }
  }, [runs.data, selectedRunId, setSearchParams]);

  const rerun = useMutation({
    mutationFn: (run: ExecutionRun) => {
      if (!run.execution_plan_id) throw new Error("This legacy run is not linked to an execution plan.");
      return executionPlansApi.rerun(run.execution_plan_id, run.id).then((response) => response.data);
    },
    onSuccess: (created) => {
      queryClient.invalidateQueries({ queryKey: ["executions", selectedProjectId] });
      setSelectedRunId(created.id);
      setRunPicked(true);
      setSearchParams({ run: created.id });
    },
  });

  const createDefect = useMutation({
    mutationFn: ({ result, payload }: { result: ExecutionResult; payload: DefectSubmission }) =>
      executionsApi.createDefect(result.id, payload).then(({ data }) => (
        payload.integration_provider === "jira" ? defectsApi.sendToJira(data.id).then((sent) => sent.data) : data
      )),
    onSuccess: () => {
      setDefectTarget(null);
      setDefectError("");
      void queryClient.invalidateQueries({ queryKey: ["defects", selectedProjectId] });
      void queryClient.invalidateQueries({ queryKey: ["executions", selectedProjectId] });
      void queryClient.invalidateQueries({ queryKey: ["dashboard", selectedProjectId] });
    },
    onError: (reason: unknown) => {
      const detail = (reason as AxiosError<{ detail?: string }>)?.response?.data?.detail;
      setDefectError(typeof detail === "string" ? detail : reason instanceof Error ? reason.message : "The defect could not be saved.");
    },
  });

  const chooseRun = (run: ExecutionRun) => {
    setSelectedRunId(run.id);
    setRunPicked(true);
    setSearchParams({ run: run.id });
    setResultSearch("");
    setResultFilter("all");
  };

  const downloadEvidence = async (assetId: string, filename: string) => {
    try {
      setDownloadError("");
      const response = await uploadsApi.download(assetId);
      const url = window.URL.createObjectURL(response.data);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (reason: unknown) {
      const detail = (reason as AxiosError<{ detail?: string }>)?.response?.data?.detail;
      setDownloadError(typeof detail === "string" ? detail : reason instanceof Error ? reason.message : "Evidence download failed");
    }
  };

  if (!selectedProjectId) return <Alert severity="info">Select a project to view reports.</Alert>;

  const summaryTotal = summary.data?.total_execution_tests ?? 0;
  const summaryPassed = summary.data?.passed_tests ?? 0;
  const summaryPassRate = summaryTotal > 0 ? Math.round(summaryPassed / summaryTotal * 100) : summary.data?.pass_rate ?? 0;
  const latestRun = summary.data?.latest_run;
  // Each total opens the cases behind it.
  const showResults = (filter: ResultFilter) => {
    setResultFilter(filter);
    document.getElementById("report-results")?.scrollIntoView({ behavior: "smooth", block: "start" });
  };
  const metricCards: Array<[string, string | number, string, (() => void)?]> = selectedRun && selectedCounts && (runPicked || !latestRun)
    ? [
      ["Tests in run", selectedCounts.total, "In the run below", () => showResults("all")],
      ["Pass rate", `${Math.round(selectedCounts.passed / Math.max(selectedCounts.total, 1) * 100)}%`, `${selectedCounts.passed} passed ÷ ${selectedCounts.total} tests`, () => showResults("passed")],
      ["Failed", selectedCounts.failed, "Needs triage", () => showResults("failed")],
      ["No clear result", selectedCounts.blocked + selectedCounts.pending + selectedCounts.skipped, "Blocked, skipped or pending", () => showResults(selectedCounts.blocked ? "blocked" : "all")],
    ]
    : latestRun
      ? [
        ["Cases in latest run", latestRun.total, latestRun.source === "autopilot" ? "Autopilot" : "Test execution", () => navigate(runPath(latestRun))],
        ["Pass rate", `${passPercent(latestRun)}%`, `${latestRun.passed} passed ÷ ${latestRun.total} cases in the run`, () => navigate(runPath(latestRun, "passed"))],
        ["Failed", latestRun.failed, "Needs triage", () => navigate(runPath(latestRun, "failed"))],
        ["No clear result", latestRun.blocked + latestRun.not_run, `${latestRun.blocked} blocked · ${latestRun.not_run} not run`, () => navigate(runPath(latestRun, latestRun.blocked ? "blocked" : undefined))],
      ]
      : [["Tests executed", summaryTotal, "Across recorded runs"], ["Pass rate", `${summaryPassRate}%`, "Passed ÷ total tests"], ["Execution runs", summary.data?.execution_runs ?? 0, "Recorded cycles"], ["Open defects", summary.data?.open_defects ?? 0, "Requiring triage"]];

  return <Box>
    <PageHeader title="Test reports" description="A concise, traceable view of every execution, result and evidence trail." actions={<Tooltip title="Refresh reports"><IconButton onClick={() => { void runs.refetch(); void summary.refetch(); void latestAutopilotJob.refetch(); if (latestAutopilotJob.data?.job_id) { void autopilotExecutions.refetch(); void autopilotRuns.refetch(); } }} aria-label="Refresh reports"><RefreshOutlinedIcon /></IconButton></Tooltip>} />
    <Grid container spacing={1.5} sx={{ mb: 2.5 }}>{metricCards.map(([label, value, helper, open]) => <Grid key={label} size={{ xs: 6, md: 3 }}><Card variant="outlined" sx={{ height: "100%" }}><CardActionArea disabled={!open} onClick={open} sx={{ height: "100%" }}><CardContent sx={{ p: 1.5, "&:last-child": { pb: 1.5 } }}><Typography variant="caption" color="text.secondary">{label}</Typography><Typography variant="h5" sx={{ mt: 0.35, fontWeight: 800 }}>{value}</Typography><Typography variant="caption" color="text.secondary">{helper}</Typography></CardContent></CardActionArea></Card></Grid>)}</Grid>

    <ProjectDefects projectId={selectedProjectId} focus={searchParams.get("show") === "defects"} />

    <Card variant="outlined" sx={{ mb: 2.5 }}>
      <CardContent sx={{ p: 1.75, "&:last-child": { pb: 1.75 } }}>
        <Stack direction={{ xs: "column", sm: "row" }} spacing={1} justifyContent="space-between" alignItems={{ sm: "center" }}>
          <Box>
            <Typography variant="h6" fontWeight={800}>Autopilot runs</Typography>
            <Typography variant="body2" color="text.secondary">Runs for the latest Autopilot analysis in this project. Open a run to see its cases and evidence.</Typography>
          </Box>
          <Button variant="outlined" onClick={() => navigate("/autopilot")}>Open Autopilot</Button>
        </Stack>
        {latestAutopilotJob.isLoading && <LinearProgress sx={{ mt: 1.5 }} />}
        {latestAutopilotJob.isError && <Alert severity="warning" sx={{ mt: 1.5 }}>Autopilot history could not be loaded. Refresh the report to retry.</Alert>}
        {!latestAutopilotJob.isLoading && !latestAutopilotJob.isError && !latestAutopilotJob.data && <Alert severity="info" sx={{ mt: 1.5 }}>No Autopilot analysis is recorded for this project yet.</Alert>}
        {latestAutopilotJob.data && <>
          <Divider sx={{ my: 1.5 }} />
          <Stack direction={{ xs: "column", sm: "row" }} spacing={0.75} alignItems={{ sm: "center" }}>
            <Typography variant="body2" fontWeight={700}>{latestAutopilotJob.data.filename}</Typography>
            <Chip size="small" variant="outlined" label={`Analysis ${displayStatus(latestAutopilotJob.data.status)}`} />
            {(autopilotRuns.isLoading || autopilotExecutions.isLoading) && <LinearProgress sx={{ flex: 1, minWidth: 80 }} />}
          </Stack>
          {autopilotRuns.isError && !autopilotRuns.data && <Box sx={{ mt: 1.25 }}><LoadFailedAlert what="Autopilot runs" onRetry={autopilotRuns.refetch} /></Box>}
          {(autopilotRuns.data?.iterations ?? []).map((run) => {
            const counts = autopilotRunCounts(run);
            const details = [phoneName(run.provider, run.device_name), new Date(run.started_at).toLocaleString(), autopilotRunDuration(run)];
            return <Box key={run.run_id} sx={{ mt: 1.25, p: 1.25, border: "1px solid", borderColor: "divider", borderRadius: 1.75 }}>
              <Stack direction={{ xs: "column", md: "row" }} spacing={1} justifyContent="space-between" alignItems={{ md: "center" }}>
                <Box sx={{ minWidth: 0 }}>
                  <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap" useFlexGap>
                    <Typography variant="body2" fontWeight={800}>Run {run.iteration}</Typography>
                    <Chip size="small" {...runOutcome(counts)} />
                    {counts.total === 0 ? <Chip size="small" variant="outlined" label="No cases run yet" /> : <>
                      <Chip size="small" variant="outlined" label={`${counts.total} ${counts.total === 1 ? "case" : "cases"}`} />
                      <Chip size="small" variant="outlined" color="success" label={`${counts.passed} passed`} />
                      <Chip size="small" variant="outlined" color="error" label={`${counts.failed} failed`} />
                      <Chip size="small" variant="outlined" color="warning" label={`${counts.blocked} blocked`} />
                      <Chip size="small" variant="outlined" label={isRunActive(run) ? `${counts.notRun} not run yet` : `${counts.notRun} not run`} />
                    </>}
                  </Stack>
                  <Typography variant="caption" color="text.secondary">{details.filter(Boolean).join(" · ")}</Typography>
                  {run.error && <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>{run.error}</Typography>}
                </Box>
                <Button size="small" startIcon={<VisibilityOutlinedIcon />} aria-label={`Open Autopilot run ${run.iteration}`} onClick={() => navigate(`/autopilot?${new URLSearchParams({ job: run.job_id, run: run.run_id })}`)}>Open run</Button>
              </Stack>
            </Box>;
          })}
          {(autopilotRuns.data?.total ?? 0) > AUTOPILOT_RUNS_SHOWN && <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 1 }}>Showing the newest {AUTOPILOT_RUNS_SHOWN} of {autopilotRuns.data!.total} runs. Open Autopilot for older runs.</Typography>}
          {autopilotExecutions.isError && <Alert severity="warning" sx={{ mt: 1.25 }}>Autopilot smoke history is temporarily unavailable.</Alert>}
          {autopilotRuns.data?.iterations.length === 0 && autopilotExecutions.data?.length === 0 && <Alert severity="info" sx={{ mt: 1.25 }}>The latest Autopilot analysis has not been run yet.</Alert>}
          {(autopilotExecutions.data ?? []).map((execution) => <Box key={execution.execution_id} sx={{ mt: 1.25, p: 1.25, border: "1px solid", borderColor: "divider", borderRadius: 1.75 }}>
            <Stack direction={{ xs: "column", md: "row" }} spacing={1} justifyContent="space-between" alignItems={{ md: "center" }}>
              <Box>
                <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap" useFlexGap>
                  <Typography variant="body2" fontWeight={800}>Autopilot smoke</Typography>
                  <Chip size="small" label={displayStatus(execution.status)} color={resultColor(execution.status)} />
                </Stack>
                <Typography variant="caption" color="text.secondary">{phoneName(execution.provider, execution.device_name)} · {new Date(execution.created_at).toLocaleString()} · {durationLabel(execution.duration_seconds * 1000)}</Typography>
              </Box>
              <Stack direction="row" spacing={0.5} flexWrap="wrap" useFlexGap>
                {execution.screenshot_asset_id && <Button size="small" startIcon={<DownloadOutlinedIcon />} onClick={() => void downloadEvidence(execution.screenshot_asset_id!, `autopilot-${execution.execution_id}-screenshot.png`)}>Screenshot</Button>}
                {execution.page_source_asset_id && <Button size="small" startIcon={<DownloadOutlinedIcon />} onClick={() => void downloadEvidence(execution.page_source_asset_id!, `autopilot-${execution.execution_id}-page-source.xml`)}>UI hierarchy</Button>}
              </Stack>
            </Stack>
          </Box>)}
        </>}
      </CardContent>
    </Card>

    {downloadError && <Alert severity="error" onClose={() => setDownloadError("")} sx={{ mb: 2 }}>{downloadError}</Alert>}
    {runs.isLoading && <LinearProgress sx={{ mb: 2 }} />}
    <Grid container spacing={2} alignItems="stretch">
      <Grid size={{ xs: 12, lg: 3 }}>
        <Card variant="outlined" sx={{ height: "100%" }}>
          <CardContent sx={{ p: 1.5, "&:last-child": { pb: 1.5 } }}>
            <Stack direction="row" justifyContent="space-between" alignItems="center" sx={{ mb: 1.25 }}><Box><Typography variant="h6" fontWeight={800}>Test execution runs</Typography><Typography variant="caption" color="text.secondary">Select a run to inspect</Typography></Box>{runs.data && <Chip size="small" label={`${runs.data.length} total`} />}</Stack>
            <TextField size="small" fullWidth value={runSearch} onChange={(event) => setRunSearch(event.target.value)} placeholder="Search runs or targets" InputProps={{ startAdornment: <SearchOutlinedIcon sx={{ mr: 0.75, color: "text.secondary" }} /> }} sx={{ mb: 1 }} />
            <FormControl size="small" fullWidth sx={{ mb: 1.25 }}><InputLabel id="report-run-filter">Status</InputLabel><Select labelId="report-run-filter" label="Status" value={runFilter} onChange={(event) => setRunFilter(event.target.value as RunFilter)}><MenuItem value="all">All statuses</MenuItem><MenuItem value="running">Running</MenuItem><MenuItem value="queued">Queued</MenuItem><MenuItem value="completed">Completed</MenuItem><MenuItem value="failed">Failed</MenuItem><MenuItem value="cancelled">Cancelled</MenuItem></Select></FormControl>
            {runs.isError && !runs.data && <LoadFailedAlert what="Test runs" onRetry={runs.refetch} />}
            {runs.data && !filteredRuns.length && <Alert severity="info">{runs.data.length ? "No runs match this filter." : "No runs from Test execution yet. Autopilot runs are listed above."}</Alert>}
            <Stack spacing={0.75} sx={{ maxHeight: { xs: 300, lg: "calc(100vh - 350px)" }, overflowY: "auto", pr: 0.25 }}>
              {filteredRuns.map((run) => <Box key={run.id} role="button" tabIndex={0} onClick={() => chooseRun(run)} onKeyDown={(event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); chooseRun(run); } }} sx={{ p: 1.1, border: "1px solid", borderColor: run.id === selectedRunId ? "primary.main" : "divider", borderRadius: 1.75, cursor: "pointer", bgcolor: run.id === selectedRunId ? "action.selected" : "background.paper", transition: "border-color .15s, background-color .15s", "&:hover": { borderColor: "primary.main" }, "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main", outlineOffset: 1 } }}>
                <Stack direction="row" spacing={0.75} alignItems="center"><Typography variant="body2" fontWeight={800} noWrap sx={{ minWidth: 0, flex: 1 }}>{run.name || "Untitled run"}</Typography><Chip size="small" {...executionOutcome(run)} sx={{ height: 21, "& .MuiChip-label": { px: 0.75, fontSize: ".66rem" } }} /></Stack>
                <Typography variant="caption" color="text.secondary" noWrap display="block" sx={{ mt: 0.35 }}>{targetLabel(run, phoneName)}</Typography>
                <Stack direction="row" justifyContent="space-between" sx={{ mt: 0.65 }}><Typography variant="caption">{run.passed_tests}/{run.total_tests} passed</Typography><Typography variant="caption" color="text.secondary">{runDate(run)}</Typography></Stack>
              </Box>)}
            </Stack>
          </CardContent>
        </Card>
      </Grid>

      <Grid size={{ xs: 12, lg: 6 }}>
        <Card variant="outlined" sx={{ height: "100%" }}>
          <CardContent>
            {!selectedRun || !selectedCounts ? <Alert severity="info">Select a run to inspect its results.</Alert> : <>
              <Stack direction={{ xs: "column", md: "row" }} justifyContent="space-between" spacing={1.25}>
                <Box sx={{ minWidth: 0 }}><Stack direction="row" spacing={0.75} alignItems="center"><TimelineOutlinedIcon color="primary" /><Typography variant="h6" fontWeight={800} noWrap>{selectedRun.name || "Untitled run"}</Typography></Stack><Typography variant="body2" color="text.secondary" sx={{ mt: 0.35 }}>{targetLabel(selectedRun, phoneName)} · {providerLabel(selectedRun)} · {runDate(selectedRun)}</Typography></Box>
                <Stack direction="row" spacing={0.8} alignItems="center"><Chip {...executionOutcome(selectedRun)} /><Button size="small" variant="outlined" startIcon={<ReplayOutlinedIcon />} disabled={selectedRun.provider === "manual" || !selectedRun.execution_plan_id || rerun.isPending || ["queued", "running"].includes(selectedRun.status)} onClick={() => rerun.mutate(selectedRun)}>Rerun</Button></Stack>
              </Stack>
              {rerun.isError && <Alert severity="error" sx={{ mt: 2 }}>{rerun.error instanceof Error ? rerun.error.message : "The run could not be queued again."}</Alert>}
              <Divider sx={{ my: 2 }} />
              <Grid container spacing={1} sx={{ mb: 2 }}>{[["Total", selectedCounts.total], ["Passed", selectedCounts.passed], ["Failed", selectedCounts.failed], ["Blocked", selectedCounts.blocked], ["Skipped or pending", selectedCounts.skipped + selectedCounts.pending]].map(([label, value]) => <Grid key={String(label)} size={{ xs: 6, sm: 4 }}><Box sx={{ p: 1.1, borderRadius: 1.75, bgcolor: "action.hover" }}><Typography variant="caption" color="text.secondary">{label}</Typography><Typography variant="h6" fontWeight={800}>{value}</Typography></Box></Grid>)}</Grid>
              <Stack id="report-results" direction={{ xs: "column", sm: "row" }} spacing={1} sx={{ mb: 1.25 }}><TextField size="small" fullWidth value={resultSearch} onChange={(event) => setResultSearch(event.target.value)} placeholder="Search cases or errors" InputProps={{ startAdornment: <SearchOutlinedIcon sx={{ mr: 0.75, color: "text.secondary" }} /> }} /><FormControl size="small" sx={{ minWidth: 170 }}><InputLabel id="report-result-filter">Result status</InputLabel><Select labelId="report-result-filter" label="Result status" value={resultFilter} onChange={(event) => setResultFilter(event.target.value as ResultFilter)}><MenuItem value="all">All results</MenuItem><MenuItem value="passed">Passed</MenuItem><MenuItem value="failed">Failed</MenuItem><MenuItem value="blocked">Blocked</MenuItem><MenuItem value="skipped">Skipped</MenuItem><MenuItem value="pending">Pending</MenuItem></Select></FormControl></Stack>
              {ledgerError && <Alert severity="error" sx={{ mb: 1 }}>{ledgerError}</Alert>}
              {selectedRun.results.length === 0 ? <Alert severity="info">This run has no per-case results yet. Refresh while the worker is running.</Alert> : !selectedResults.length ? <Alert severity="info">No results match the current filter.</Alert> : <Stack spacing={0.9} sx={{ maxHeight: { lg: "calc(100vh - 520px)" }, overflowY: { lg: "auto" }, pr: { lg: 0.5 } }}>
                {selectedResults.map((result) => <Box key={result.id} sx={{ p: 1.1, border: "1px solid", borderColor: result.status === "failed" ? "error.light" : "divider", borderRadius: 1.75 }}>
                  <Stack direction={{ xs: "column", sm: "row" }} justifyContent="space-between" spacing={0.75}><Box sx={{ minWidth: 0, flex: 1 }}><Typography variant="body2" fontWeight={800}>{result.test_case_key} · {result.scenario}</Typography><Typography variant="caption" color={result.status === "failed" ? "error.main" : "text.secondary"}>{result.error_message || durationLabel(result.duration_ms)}</Typography></Box><Stack direction="row" spacing={0.6} alignItems="center" flexWrap="wrap" useFlexGap><Chip size="small" label={displayStatus(result.status)} color={resultColor(result.status)} />{(result.defects ?? []).map((defect) => <DefectIssue key={defect.id} defect={defect} onSent={() => { void queryClient.invalidateQueries({ queryKey: ["executions", selectedProjectId] }); }} />)}{result.status === "failed" && !result.defects?.length && <Button size="small" color="error" variant="outlined" onClick={(event) => { event.stopPropagation(); setDefectError(""); setDefectTarget({ run: selectedRun, result }); }}>Log defect</Button>}</Stack></Stack>
                  {result.evidence && <Stack direction="row" spacing={0.8} flexWrap="wrap" useFlexGap sx={{ mt: 0.8 }}>{typeof result.evidence.final_url === "string" && <Chip size="small" variant="outlined" label={`URL: ${result.evidence.final_url}`} />}{typeof result.evidence.current_package === "string" && <Chip size="small" variant="outlined" label={`Package: ${result.evidence.current_package}`} />}{typeof result.evidence.screenshot_asset_id === "string" && <Button size="small" startIcon={<DownloadOutlinedIcon />} onClick={() => downloadEvidence(result.evidence!.screenshot_asset_id as string, `${selectedRun.name}-launch.png`)}>Screenshot</Button>}{typeof result.evidence.page_source_asset_id === "string" && <Button size="small" startIcon={<DownloadOutlinedIcon />} onClick={() => downloadEvidence(result.evidence!.page_source_asset_id as string, `${selectedRun.name}-page-source.xml`)}>Page source</Button>}</Stack>}
                  {result.traceability?.design_run_id && <Box component="details" sx={{ mt: 0.9 }}>
                    <Typography component="summary" variant="body2" sx={{ cursor: "pointer" }}>Case traceability</Typography>
                    <Stack spacing={0.4} sx={{ my: 0.75, overflowWrap: "anywhere" }}>
                      <Typography variant="caption">Requirement {result.traceability.requirement_ref || result.traceability.requirement_id || "reference unavailable"}</Typography>
                      {result.traceability.document_analysis_id && <Typography variant="caption">Document baseline {result.traceability.document_analysis_id}</Typography>}
                      {result.traceability.app_sha256 && <Typography variant="caption">Build SHA-256 {result.traceability.app_sha256}</Typography>}
                      {result.traceability.device_name && <Typography variant="caption">Device {result.traceability.device_name}</Typography>}
                      {Object.keys(result.traceability.fixture_bindings ?? {}).length > 0 && <Typography variant="caption">Test Data {Object.keys(result.traceability.fixture_bindings ?? {}).join(", ")}</Typography>}
                      <Typography variant="caption">Run {selectedRun.id}</Typography>
                      <Typography variant="caption">Result {result.id}</Typography>
                      <Box><Button size="small" onClick={() => navigate(`/design?run=${encodeURIComponent(result.traceability?.design_run_id || "")}`)}>Open source in Test Design</Button></Box>
                    </Stack>
                  </Box>}
                  {typeof result.evidence?.business_reference === "string" && <Stack direction={{ xs: "column", sm: "row" }} spacing={0.8} sx={{ mt: 0.8 }} alignItems={{ sm: "center" }}>
                    <Typography variant="caption">Reference {result.evidence.business_reference}</Typography>
                    {result.evidence.business_verification === "awaiting_ledger" && <Button component="label" size="small" variant="outlined" disabled={importLedger.isPending}>
                      {importLedger.isPending && importLedger.variables?.resultId === result.id ? "Importing…" : "Import signed ledger evidence"}
                      <input hidden type="file" accept=".json,application/json" onChange={(event) => {
                        const file = event.target.files?.[0];
                        event.target.value = "";
                        if (!file) return;
                        setLedgerError("");
                        importLedger.mutate({ resultId: result.id, file });
                      }} />
                    </Button>}
                    {result.evidence.business_verification === "verified" && <Chip size="small" color="success" label="Ledger verified" />}
                    {result.evidence.business_verification === "mismatch" && <Chip size="small" color="error" label="Ledger mismatch" />}
                  </Stack>}
                  {result.evidence?.manual === true && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 0.5 }}>Recorded by {String(result.evidence.recorded_by || "a team member")}{result.status === "passed" && result.evidence.note ? `: ${String(result.evidence.note)}` : ""}</Typography>}
                  {ledgerDetails(result) && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 0.5 }}>{ledgerDetails(result)}</Typography>}
                </Box>)}
              </Stack>}
              {evidenceIds(selectedRun).length > 0 && <Typography variant="caption" color="text.secondary" display="block" sx={{ mt: 1.5 }}>Evidence assets are linked to this report and intentionally excluded from the general Upload Repository list.</Typography>}
            </>}
          </CardContent>
        </Card>
      </Grid>

      <Grid size={{ xs: 12, lg: 3 }}>{selectedRun && selectedCounts ? <RunOverview run={selectedRun} counts={selectedCounts} /> : <Card variant="outlined" sx={{ height: "100%" }}><CardContent><Stack spacing={1}><VisibilityOutlinedIcon color="primary" /><Typography variant="h6" fontWeight={800}>Run overview</Typography><Typography variant="body2" color="text.secondary">Choose a run to see status distribution, target metadata, duration and evidence context.</Typography></Stack></CardContent></Card>}</Grid>
    </Grid>
    <DefectLogDialog
      open={Boolean(defectTarget)}
      testKey={defectTarget?.result.test_case_key || ""}
      testTitle={defectTarget?.result.scenario || ""}
      sourceLabel="execution result"
      failure={defectTarget?.result.error_message || ""}
      defaultDescription={defectTarget ? defaultDefectDescription(defectTarget.run, defectTarget.result, phoneName) : ""}
      evidenceLabels={defectTarget ? defectEvidenceLabels(defectTarget.result) : []}
      busy={createDefect.isPending}
      error={defectError}
      onClose={() => { if (!createDefect.isPending) { setDefectTarget(null); setDefectError(""); } }}
      onSubmit={(payload) => { if (defectTarget) createDefect.mutate({ result: defectTarget.result, payload }); }}
    />
  </Box>;
}

