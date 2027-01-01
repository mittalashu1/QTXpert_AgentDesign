import { ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Checkbox,
  Chip,
  Collapse,
  Divider,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  InputLabel,
  LinearProgress,
  MenuItem,
  Select,
  Stack,
  Step,
  StepLabel,
  Stepper,
  TextField,
  Typography,
  Switch,
} from "@mui/material";
import Grid from "@mui/material/Grid2";
import PlayArrowIcon from "@mui/icons-material/PlayArrow";
import AddTaskOutlinedIcon from "@mui/icons-material/AddTaskOutlined";
import FactCheckOutlinedIcon from "@mui/icons-material/FactCheckOutlined";
import RuleOutlinedIcon from "@mui/icons-material/RuleOutlined";
import CloudUploadOutlinedIcon from "@mui/icons-material/CloudUploadOutlined";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import OpenInNewOutlinedIcon from "@mui/icons-material/OpenInNewOutlined";
import SearchOutlinedIcon from "@mui/icons-material/SearchOutlined";
import SaveOutlinedIcon from "@mui/icons-material/SaveOutlined";
import { AxiosError } from "axios";
import { executionPlansApi, executionsApi, testCasesApi, uploadsApi } from "@/services/api";
import { useSelectedProject } from "@/hooks/useSelectedProject";
import LoadFailedAlert from "@/components/LoadFailedAlert";
import PageHeader from "@/components/PageHeader";
import RepositoryAssetPicker from "@/components/RepositoryAssetPicker";
import ManualResultsDialog from "@/components/ManualResultsDialog";
import NewFixtureValue from "@/components/NewFixtureValue";
import LaptopConnection from "@/components/LaptopConnection";
import { useLaptops, usePhoneName } from "@/hooks/useLaptops";
import { executionOutcome } from "@/utils/runs";
import { testSetVersion } from "@/utils/testSets";
import { repositoryAssetExtension, useRepositoryAssets } from "@/components/repositoryAssets";
import type {
  AuthoredAutomation, ExecutionAttention, ExecutionFixtureBinding, ExecutionPlan, ExecutionPlanCase, ExecutionProvider, ExecutionRun,
  ExecutionTargetKind, UploadedAsset,
} from "@/types/domain";

const planStorageKey = (projectId: string) => `qtxpert-execution-plan:${projectId}`;

type CaseExecutionUpdate = {
  id: string;
  steps?: string[];
  expected_result?: string;
  test_data?: Record<string, unknown> | null;
  automation?: AuthoredAutomation | null;
};

const STEPS = ["Choose a test set", "Check what is ready", "Run", "See the results"];

const ATTENTION_BUTTONS: Partial<Record<ExecutionAttention["action"], string>> = {
  prepare_steps: "Prepare the steps",
  test_data: "Add the value",
  sign_in: "Add the account",
  approval: "Add the detail",
  choose_target: "Change the target",
  import_again: "Choose a test set",
};

const READINESS_LABELS: Record<string, string> = {
  ready: "Ready",
  pending: "Not checked yet",
  blocked: "Needs you",
  approval_required: "Needs approval",
  manual_review: "Run by a person",
  not_selected: "Not checked yet",
};

const PLAN_STATUS_LABELS: Record<string, string> = {
  draft: "not run yet", ready: "ready", blocked: "needs you", queued: "waiting", running: "running",
  completed: "finished", failed: "ended early", cancelled: "cancelled",
};

const scrollTo = (id: string) => document.getElementById(id)?.scrollIntoView({ behavior: "smooth", block: "center" });

type ApiErrorDetail = {
  loc?: unknown;
  msg?: unknown;
  message?: unknown;
  detail?: unknown;
};

function apiErrorMessage(reason: unknown, fallback: string): string {
  const error = reason as AxiosError<{ detail?: unknown }>;
  const detail = error?.response?.data?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;

  if (Array.isArray(detail)) {
    const messages = detail.map((item) => {
      if (typeof item === "string") return item;
      if (!item || typeof item !== "object") return String(item);
      const entry = item as ApiErrorDetail;
      const message = typeof entry.msg === "string"
        ? entry.msg
        : typeof entry.message === "string"
          ? entry.message
          : typeof entry.detail === "string" ? entry.detail : "";
      const location = Array.isArray(entry.loc)
        ? entry.loc.filter((part): part is string | number => typeof part === "string" || typeof part === "number").join(".")
        : "";
      return message ? (location ? `${location}: ${message}` : message) : "";
    }).filter(Boolean);
    if (messages.length) return messages.join(" · ");
  }

  if (detail && typeof detail === "object") {
    const entry = detail as ApiErrorDetail;
    const message = typeof entry.message === "string"
      ? entry.message
      : typeof entry.msg === "string"
        ? entry.msg
        : typeof entry.detail === "string" ? entry.detail : "";
    if (message) return message;
  }

  if (reason instanceof Error && reason.message) return reason.message;
  const status = error?.response?.status;
  return status ? `${fallback} (HTTP ${status})` : fallback;
}

function compactTitle(value: string, maxLength = 68) {
  const normalized = value.trim();
  if (normalized.length <= maxLength) return normalized;
  return `${normalized.slice(0, maxLength - 1).trimEnd()}…`;
}

function planTitle(plan: ExecutionPlan, maxLength = 68) {
  return compactTitle(plan.name || plan.source_title || "Execution plan", maxLength);
}

function sourceRunTitle(run: { title?: string | null; requirement_summary: string | null; generation_profile: string }) {
  return compactTitle(run.title || run.requirement_summary || `${run.generation_profile} test set`);
}

function readinessColor(readiness: string): "success" | "error" | "warning" | "info" | "default" {
  if (readiness === "ready") return "success";
  if (readiness === "blocked") return "error";
  if (readiness === "approval_required" || readiness === "manual_review") return "warning";
  if (readiness === "pending") return "info";
  return "default";
}

function executionTargetLabel(run: ExecutionRun, phoneName: ReturnType<typeof usePhoneName>) {
  if (run.provider === "manual") return "Run by a person";
  if (run.target_kind === "android") return `Android · ${phoneName(run.provider, run.device_name) || "device"}${run.platform_version ? ` · ${run.platform_version}` : ""}`;
  if (run.target_kind === "ios") return `iOS · ${run.device_name || "device"}${run.platform_version ? ` · ${run.platform_version}` : ""}`;
  return `Web · ${run.base_url || "target unavailable"}`;
}

function executionRunDate(run: ExecutionRun) {
  return new Date(run.completed_at || run.started_at || run.created_at).toLocaleString();
}

export default function TestExecutionPage() {
  const { selectedProjectId, selectedProject } = useSelectedProject();
  const phoneName = usePhoneName();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const [searchParams, setSearchParams] = useSearchParams();
  const requestedDesign = searchParams.get("design") || "";
  const [sourceRunId, setSourceRunId] = useState(requestedDesign);
  const [planId, setPlanId] = useState("");
  const [recordingManual, setRecordingManual] = useState(false);
  const [manualRun, setManualRun] = useState<ExecutionRun | null>(null);
  const [startedRun, setStartedRun] = useState<ExecutionRun | null>(null);
  const [planName, setPlanName] = useState("");
  const [casesOpen, setCasesOpen] = useState(false);
  const [suiteType, setSuiteType] = useState<"smoke" | "feature" | "regression" | "deep_regression">("regression");
  const [targetKind, setTargetKind] = useState<ExecutionTargetKind>("web");
  const [provider, setProvider] = useState<ExecutionProvider>("playwright");
  const [localRunnerId, setLocalRunnerId] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [appAssetId, setAppAssetId] = useState("");
  const [deviceName, setDeviceName] = useState("Google Pixel 8");
  const [platformVersion, setPlatformVersion] = useState("14.0");
  const [noReset, setNoReset] = useState(false);
  const [autoGrantPermissions, setAutoGrantPermissions] = useState(true);
  const [runName, setRunName] = useState("");
  const [preflightSignature, setPreflightSignature] = useState("");
  const [failedCheck, setFailedCheck] = useState("");
  const [caseFilter, setCaseFilter] = useState("all");
  const [caseSearch, setCaseSearch] = useState("");
  const [runSearch, setRunSearch] = useState("");
  const [runFilter, setRunFilter] = useState("all");
  const [selection, setSelection] = useState<Record<string, boolean>>({});
  const [modes, setModes] = useState<Record<string, "automated" | "manual">>({});
  const [selectionDirty, setSelectionDirty] = useState(false);
  const [inputDraft, setInputDraft] = useState<Record<string, string>>({});
  const [inputDirty, setInputDirty] = useState(false);
  const [caseEditor, setCaseEditor] = useState<{
    id: string;
    steps: string;
    expectedResult: string;
    testData: string;
    automation: string;
  } | null>(null);
  const [caseEditorError, setCaseEditorError] = useState("");
  const [uploadError, setUploadError] = useState("");

  const history = useQuery({
    queryKey: ["execution-source-runs", selectedProjectId],
    queryFn: () => testCasesApi.historySummaries(selectedProjectId!, 200, 0).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
  });
  const mobileAssets = useRepositoryAssets({
    projectId: selectedProjectId,
    extensions: ["apk", "ipa"],
    excludeCategories: ["autopilot_evidence", "execution_evidence"],
    excludeSourceModules: ["autopilot_evidence", "execution_report"],
    cacheKey: "execution-mobile-assets",
  });
  const plans = useQuery({
    queryKey: ["execution-plans", selectedProjectId],
    queryFn: () => executionPlansApi.list(selectedProjectId!).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
  });
  const plan = useQuery({
    queryKey: ["execution-plan", planId],
    queryFn: () => executionPlansApi.get(planId).then((response) => response.data),
    enabled: Boolean(planId),
  });
  const runs = useQuery({
    queryKey: ["executions", selectedProjectId],
    queryFn: () => executionsApi.list(selectedProjectId!).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
    refetchInterval: (query) => query.state.data?.some((run) => ["queued", "running"].includes(run.status)) ? 4000 : false,
  });

  const appUpload = useMutation({
    mutationFn: (file: File) => uploadsApi.upload(file, {
      projectId: selectedProjectId!,
      sourceModule: "test_execution",
      category: file.name.toLowerCase().endsWith(".ipa") ? "ipa" : "apk",
    }).then((response) => response.data),
    onSuccess: (asset: UploadedAsset) => {
      setAppAssetId(asset.id);
      setUploadError("");
      queryClient.invalidateQueries({ queryKey: ["execution-mobile-assets", selectedProjectId] });
      setPreflightSignature("");
    },
    onError: (reason) => setUploadError(apiErrorMessage(reason, "The mobile app could not be uploaded.")),
  });

  // Reopen the plan that was open last time in this project, if it still exists.
  useEffect(() => {
    if (!selectedProjectId || !plans.data || requestedDesign) return;
    const remembered = localStorage.getItem(planStorageKey(selectedProjectId));
    if (remembered && plans.data.some((item) => item.id === remembered)) setPlanId((current) => current || remembered);
  }, [plans.data, requestedDesign, selectedProjectId]);

  const openPlan = (id: string) => {
    setPlanId(id);
    setManualRun(null);
    setStartedRun(null);
    if (id) localStorage.setItem(planStorageKey(selectedProjectId!), id);
    else localStorage.removeItem(planStorageKey(selectedProjectId!));
  };

  const completedRuns = useMemo(
    () => (history.data ?? []).filter((run) => run.status === "completed" && run.test_case_count > 0),
    [history.data],
  );
  const currentPlan = plan.data;
  const currentCases = useMemo(() => currentPlan?.cases ?? [], [currentPlan]);
  const selectedFixtureKeys = useMemo(() => [...new Set(currentCases.flatMap((item) => (
    selection[item.id] && (modes[item.id] ?? item.execution_mode) === "automated"
      && item.automation?.target_kind === targetKind
      ? item.automation.steps.flatMap((step) => step.input_key ? [step.input_key] : [])
      : []
  )))].sort(), [currentCases, modes, selection, targetKind]);
  const fixtures = useQuery({
    queryKey: ["execution-fixtures", planId, targetKind, appAssetId, baseUrl.trim()],
    queryFn: () => executionPlansApi.fixtures(planId, {
      target_kind: targetKind, app_asset_id: appAssetId || undefined, base_url: baseUrl.trim() || undefined,
    }).then((response) => response.data),
    enabled: Boolean(planId && selectedFixtureKeys.length && (targetKind === "web" ? baseUrl.trim() : appAssetId)),
  });
  const { query: runners, devices: pairedDevices } = useLaptops(`${localRunnerId}/${deviceName}`);
  const suggestion = useQuery({
    queryKey: ["execution-suggested-target", planId],
    queryFn: () => executionPlansApi.suggestedTarget(planId).then((response) => response.data),
    enabled: Boolean(planId),
    retry: false,
    staleTime: Infinity,
  });
  const sourceRun = useMemo(
    () => currentPlan?.source_generation_run_id
      ? (history.data ?? []).find((item) => item.id === currentPlan.source_generation_run_id)
      : undefined,
    [currentPlan?.source_generation_run_id, history.data],
  );
  const selectedMobileAsset = useMemo(
    () => mobileAssets.assets.find((asset) => asset.id === appAssetId) ?? null,
    [appAssetId, mobileAssets.assets],
  );
  const targetPayload = useMemo(() => ({
    target_kind: targetKind,
    provider: targetKind === "web" ? "playwright" as const : provider,
    ...(targetKind === "web"
      ? { base_url: baseUrl.trim() }
      : {
        app_asset_id: appAssetId || undefined,
        device_name: deviceName.trim() || undefined,
        platform_version: provider === "local_runner" ? undefined : platformVersion.trim() || undefined,
        local_runner_id: provider === "local_runner" ? localRunnerId : undefined,
        no_reset: noReset,
        auto_grant_permissions: autoGrantPermissions,
      }),
  }), [appAssetId, autoGrantPermissions, baseUrl, deviceName, localRunnerId, noReset, platformVersion, provider, targetKind]);
  const explorationTarget = {
    target_kind: targetKind,
    ...(targetKind === "web" ? { base_url: baseUrl.trim() } : { app_asset_id: appAssetId || undefined }),
  };
  const targetSignature = useMemo(() => JSON.stringify(targetPayload), [targetPayload]);
  const targetConfigured = targetKind === "web"
    ? Boolean(baseUrl.trim())
    : Boolean(appAssetId && deviceName.trim() && provider !== "playwright"
      && (provider !== "local_runner" || pairedDevices.some((device) => device.value === `${localRunnerId}/${deviceName}`)));

  useEffect(() => {
    if (!currentPlan) return;
    const nextSelection: Record<string, boolean> = {};
    const nextModes: Record<string, "automated" | "manual"> = {};
    currentPlan.cases.forEach((item) => {
      nextSelection[item.id] = item.selected;
      nextModes[item.id] = item.execution_mode;
    });
    setSelection(nextSelection);
    setModes(nextModes);
    setSelectionDirty(false);
    setInputDraft(currentPlan.input_references ?? {});
    setInputDirty(false);
    setRunName((value) => value || `${currentPlan.name} run`);
  }, [currentPlan]);

  useEffect(() => {
    if (targetKind === "web") {
      setAppAssetId("");
      return;
    }
    const selected = mobileAssets.assets.find((asset) => asset.id === appAssetId);
    if (selected && repositoryAssetExtension(selected) !== (targetKind === "android" ? "apk" : "ipa")) {
      setAppAssetId("");
    }
  }, [appAssetId, mobileAssets.assets, targetKind]);

  const chooseTargetKind = (next: ExecutionTargetKind) => {
    setTargetKind(next);
    const onLaptop = next === "android" && pairedDevices.length > 0;
    setProvider(next === "web" ? "playwright" : onLaptop ? "local_runner" : "browserstack");
    setLocalRunnerId("");
    setDeviceName(onLaptop ? "" : next === "ios" ? "iPhone 15" : "Google Pixel 8");
    setPlatformVersion(next === "ios" ? "17" : "14.0");
    setPreflightSignature("");
  };

  // Fill in what this plan ran on last, or what Autopilot explored. A person can change it.
  const filledPlan = useRef("");
  useEffect(() => {
    const suggested = suggestion.data;
    if (!planId || !suggested || filledPlan.current === planId) return;
    filledPlan.current = planId;
    if (!suggested.target_kind) return;
    setTargetKind(suggested.target_kind);
    setBaseUrl(suggested.base_url ?? "");
    setAppAssetId(suggested.app_asset_id ?? "");
    setPreflightSignature("");
    if (suggested.target_kind === "web") {
      setProvider("playwright");
      return;
    }
    const hosted = suggested.target_kind === "ios" || suggested.provider === "browserstack";
    setProvider(hosted ? "browserstack" : "local_runner");
    setLocalRunnerId(hosted ? "" : suggested.local_runner_id ?? "");
    setDeviceName(suggested.device_name ?? (!hosted ? "" : suggested.target_kind === "ios" ? "iPhone 15" : "Google Pixel 8"));
    setPlatformVersion(suggested.platform_version ?? (suggested.target_kind === "ios" ? "17" : "14.0"));
  }, [planId, suggestion.data]);

  // Use the connected phone, unless the chosen one is still there.
  useEffect(() => {
    if (targetKind !== "android" || provider !== "local_runner" || !pairedDevices.length) return;
    if (pairedDevices.some((device) => device.value === `${localRunnerId}/${deviceName}`)) return;
    const phone = pairedDevices.find((device) => device.serial === deviceName) ?? pairedDevices[0];
    setLocalRunnerId(phone.runnerId);
    setDeviceName(phone.serial);
  }, [deviceName, localRunnerId, pairedDevices, provider, targetKind]);

  const importPlan = useMutation({
    mutationFn: (generationRunId: string) => executionPlansApi.import({
      project_id: selectedProjectId!,
      generation_run_id: generationRunId,
      name: planName.trim() || undefined,
      suite_type: suiteType,
    }).then((response) => response.data),
    onSuccess: (created) => {
      openPlan(created.id);
      setPlanName("");
      const targets = new Set(created.cases.flatMap((item) => item.automation ? [item.automation.target_kind] : []));
      if (targets.size === 1) chooseTargetKind([...targets][0]);
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
      queryClient.invalidateQueries({ queryKey: ["execution-plan", created.id] });
    },
  });

  // A link from another page opens its test set, without importing it twice.
  const openedDesign = useRef("");
  useEffect(() => {
    if (!requestedDesign || !plans.data || openedDesign.current === requestedDesign) return;
    openedDesign.current = requestedDesign;
    const existing = plans.data.find((item) => (
      item.source_generation_run_id === requestedDesign && ["draft", "ready", "blocked"].includes(item.status)
    ));
    if (existing) openPlan(existing.id);
    else importPlan.mutate(requestedDesign);
    setSearchParams({}, { replace: true });
  });

  const saveSelection = useMutation({
    mutationFn: (override?: CaseExecutionUpdate) => executionPlansApi.updateCases(
      planId,
      currentCases.map((item) => ({
        id: item.id,
        selected: Boolean(selection[item.id]),
        execution_mode: modes[item.id] ?? item.execution_mode,
        ...(override?.id === item.id ? {
          steps: override.steps,
          expected_result: override.expected_result,
          test_data: override.test_data,
          automation: override.automation,
        } : {}),
      })),
    ).then((response) => response.data),
    onSuccess: (updated) => {
      queryClient.setQueryData(["execution-plan", updated.id], updated);
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
      setPreflightSignature("");
      setSelectionDirty(false);
    },
  });

  const saveInputs = useMutation({
    mutationFn: () => executionPlansApi.updateInputs(planId, inputDraft).then((response) => response.data),
    onSuccess: (updated) => {
      queryClient.setQueryData(["execution-plan", updated.id], updated);
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
      setPreflightSignature("");
      setInputDirty(false);
    },
  });

  const saveFixtures = useMutation({
    mutationFn: (bindings: Record<string, ExecutionFixtureBinding>) =>
      executionPlansApi.bindFixtures(planId, bindings).then((response) => response.data),
    onSuccess: (updated) => {
      queryClient.setQueryData(["execution-plan", updated.id], updated);
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
      setPreflightSignature("");
    },
  });

  const saveNewFixture = useMutation({
    mutationFn: (item: { input_key: string; value: string }) =>
      executionPlansApi.saveFixture(planId, { ...explorationTarget, ...item }).then((response) => response.data),
    onSuccess: (updated) => {
      queryClient.setQueryData(["execution-plan", updated.id], updated);
      queryClient.invalidateQueries({ queryKey: ["execution-fixtures", updated.id] });
      setPreflightSignature("");
    },
  });

  const prepareAutomation = useMutation({
    mutationFn: () => executionPlansApi.prepareAutomation(planId, explorationTarget).then((response) => response.data),
    onSuccess: (updated) => {
      queryClient.setQueryData(["execution-plan", updated.id], updated);
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
      queryClient.invalidateQueries({ queryKey: ["execution-fixtures", updated.id] });
      setPreflightSignature("");
    },
  });

  const preflight = useMutation({
    mutationFn: () => executionPlansApi.preflight(planId, targetPayload).then((response) => response.data),
    onSuccess: (updated) => {
      queryClient.setQueryData(["execution-plan", updated.id], updated);
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
      setPreflightSignature(targetSignature);
    },
    onError: () => setFailedCheck(targetSignature),
  });

  const execute = useMutation({
    mutationFn: () => executionPlansApi.execute(planId, { ...targetPayload, ready_only: true, name: runName.trim() || undefined }).then((response) => response.data),
    onSuccess: (started) => {
      setStartedRun(started);
      queryClient.invalidateQueries({ queryKey: ["executions", selectedProjectId] });
      queryClient.invalidateQueries({ queryKey: ["execution-plan", planId] });
      queryClient.invalidateQueries({ queryKey: ["execution-plans", selectedProjectId] });
    },
  });

  const onMobileFile = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    const extension = file.name.toLowerCase().split(".").pop();
    const expected = targetKind === "ios" ? "ipa" : "apk";
    if (targetKind === "web" || extension !== expected) {
      setUploadError(`Select a .${expected} file for the chosen mobile target.`);
      return;
    }
    appUpload.mutate(file);
  };

  const openCaseEditor = (item: ExecutionPlanCase) => {
    setCaseEditorError("");
    setCaseEditor({
      id: item.id,
      steps: (item.steps ?? []).join("\n"),
      expectedResult: item.expected_result ?? "",
      testData: item.test_data ? JSON.stringify(item.test_data, null, 2) : "",
      automation: item.automation ? JSON.stringify(item.automation, null, 2) : "",
    });
  };

  const saveCaseEditor = () => {
    if (!caseEditor) return;
    const steps = caseEditor.steps.split("\n").map((step) => step.trim()).filter(Boolean);
    if (!steps.length) {
      setCaseEditorError("Add at least one explicit automation step before saving.");
      return;
    }
    if (!caseEditor.expectedResult.trim()) {
      setCaseEditorError("Add the expected result so the runner knows what to verify.");
      return;
    }
    let testData: Record<string, unknown> | null = null;
    if (caseEditor.testData.trim()) {
      try {
        const parsed: unknown = JSON.parse(caseEditor.testData);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
          setCaseEditorError("Test data must be a JSON object, for example { \"account_reference\": \"qa-001\" }.");
          return;
        }
        testData = parsed as Record<string, unknown>;
      } catch {
        setCaseEditorError("Test data must be valid JSON, or leave it empty when no data is needed.");
        return;
      }
    }
    let automation: AuthoredAutomation | null = null;
    if (caseEditor.automation.trim()) {
      try {
        const parsed: unknown = JSON.parse(caseEditor.automation);
        if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error("object expected");
        automation = parsed as AuthoredAutomation;
      } catch {
        setCaseEditorError("Authored automation must be a JSON object. Use the same format as generated automation.");
        return;
      }
    }
    setCaseEditorError("");
    saveSelection.mutate(
      { id: caseEditor.id, steps, expected_result: caseEditor.expectedResult.trim(), test_data: testData, automation },
      {
        onSuccess: () => setCaseEditor(null),
        onError: (reason) => setCaseEditorError(apiErrorMessage(reason, "The execution case could not be saved.")),
      },
    );
  };

  const filteredCases = useMemo(() => {
    const search = caseSearch.trim().toLowerCase();
    return currentCases.filter((item) => {
      const matchesFilter = caseFilter === "all"
        || (caseFilter === "selected" && selection[item.id])
        || (caseFilter === "automation" && item.is_automation_candidate)
        || (caseFilter === "blocked" && ["blocked", "approval_required", "manual_review"].includes(item.readiness));
      const matchesSearch = !search || `${item.test_case_key} ${item.scenario} ${item.test_type}`.toLowerCase().includes(search);
      return matchesFilter && matchesSearch;
    });
  }, [caseFilter, caseSearch, currentCases, selection]);

  const caseGroups = useMemo(() => {
    const groups = new Map<string, ExecutionPlanCase[]>();
    filteredCases.forEach((item) => {
      const key = item.test_type || "functional";
      const current = groups.get(key) ?? [];
      current.push(item);
      groups.set(key, current);
    });
    return [...groups.entries()];
  }, [filteredCases]);

  const filteredExecutionRuns = useMemo(() => {
    const search = runSearch.trim().toLowerCase();
    return [...(runs.data ?? [])]
      .filter((run) => runFilter === "all" || run.status === runFilter)
      .filter((run) => !search || `${run.name} ${executionTargetLabel(run, phoneName)} ${run.provider}`.toLowerCase().includes(search))
      .sort((left, right) => new Date(right.completed_at || right.created_at).getTime() - new Date(left.completed_at || left.created_at).getTime());
  }, [runFilter, runSearch, runs.data, phoneName]);

  const selectedAutomated = currentCases.filter((item) => selection[item.id] && (modes[item.id] ?? item.execution_mode) === "automated");
  const selectedManual = currentCases.filter((item) => item.selected && item.execution_mode === "manual");
  const planEditable = Boolean(currentPlan && ["draft", "ready", "blocked"].includes(currentPlan.status));
  const globalInputRequirements = (currentPlan?.input_requirements ?? []).filter((item) => !item.key.startsWith("case:"));
  const readyCases = selectedAutomated.filter((item) => item.readiness === "ready");
  const attention = currentPlan?.attention ?? [];
  const attentionCount = attention.reduce((total, group) => total + group.case_ids.length, 0);
  const checked = preflightSignature === targetSignature;
  const settled = !selectionDirty && !inputDirty && !saveFixtures.isPending && !saveInputs.isPending && !saveSelection.isPending
    && !saveNewFixture.isPending && !prepareAutomation.isPending;
  const canPrepare = planEditable && !selectionDirty && !inputDirty && (targetKind === "web" ? Boolean(baseUrl.trim()) : Boolean(appAssetId));
  const canExecute = Boolean(currentPlan && targetConfigured && checked && settled && readyCases.length > 0 && !execute.isPending);
  const nextStep = !planEditable ? "This plan has already run. Open its results below, or choose the test set again to run it once more."
    : targetKind === "web" && !baseUrl.trim() ? "Enter the address of the website to test."
      : targetKind !== "web" && !appAssetId ? "Choose the app file to test."
        : !targetConfigured ? "Connect your phone to the laptop, or choose a hosted phone."
          : !selectedAutomated.length ? "Choose at least one case to run." : "";

  // Check the cases as soon as the target is filled in, and again after each change.
  const checkNow = Boolean(currentPlan && planEditable && targetConfigured && settled && selectedAutomated.length && !checked
    && !preflight.isPending && !(preflight.isError && failedCheck === targetSignature));
  useEffect(() => {
    if (!checkNow) return;
    const timer = window.setTimeout(() => preflight.mutate(), 700);
    return () => window.clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [checkNow, targetSignature, planId]);

  const attend = (group: ExecutionAttention) => {
    if (group.action === "prepare_steps") return prepareAutomation.mutate();
    if (group.action === "choose_target") return scrollTo("execution-target");
    if (group.action === "import_again") return scrollTo("execution-source");
    if (group.action === "test_data" && selectedFixtureKeys.length) return scrollTo("execution-test-data");
    if (group.action === "sign_in" && selectedFixtureKeys.length && !globalInputRequirements.length) return scrollTo("execution-test-data");
    if (group.action !== "edit_case" && globalInputRequirements.length) return scrollTo("execution-details");
    const first = currentCases.find((item) => item.id === group.case_ids[0]);
    if (first) openCaseEditor(first);
  };
  const planRuns = (runs.data ?? []).filter((run) => !planId || run.execution_plan_id === planId);
  const activeStep = !currentPlan ? 0 : planRuns.length ? 3 : checked && readyCases.length > 0 ? 2 : 1;

  if (!selectedProjectId) {
    return <Alert severity="info">Create or select a project to run its test cases.</Alert>;
  }

  return (
    <Box>
      <PageHeader
        title="Test execution"
        description="Choose a test set, check what QTXpert filled in, and run it on a website or a phone."
      />

      <Box sx={{ mb: 2 }}><LaptopConnection /></Box>

      <Stepper activeStep={activeStep} alternativeLabel sx={{ mb: 2 }}>
        {STEPS.map((label) => <Step key={label}><StepLabel>{label}</StepLabel></Step>)}
      </Stepper>

      <Card id="execution-source" variant="outlined" sx={{ mb: 2 }}>
        <CardContent>
          <Stack direction={{ xs: "column", md: "row" }} spacing={2} alignItems={{ md: "flex-end" }}>
            <FormControl fullWidth>
              <InputLabel id="source-run-label">Test set from Test design</InputLabel>
              <Select
                labelId="source-run-label"
                label="Test set from Test design"
                value={sourceRunId}
                onChange={(event) => setSourceRunId(event.target.value)}
              >
                <MenuItem value=""><em>Choose a test set</em></MenuItem>
                {completedRuns.map((run) => (
                  <MenuItem key={run.id} value={run.id} title={run.title || run.requirement_summary || undefined}>
                    <Box sx={{ maxWidth: { xs: 260, md: 560 }, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
                      {sourceRunTitle(run)}{testSetVersion(run)} · {run.test_case_count} cases · {new Date(run.created_at).toLocaleDateString()}
                    </Box>
                  </MenuItem>
                ))}
              </Select>
            </FormControl>
            <FormControl sx={{ minWidth: 180 }}>
              <InputLabel id="suite-type-label">Suite type</InputLabel>
              <Select labelId="suite-type-label" label="Suite type" value={suiteType} onChange={(event) => setSuiteType(event.target.value as typeof suiteType)}>
                <MenuItem value="smoke">Smoke</MenuItem>
                <MenuItem value="feature">Feature</MenuItem>
                <MenuItem value="regression">Regression</MenuItem>
                <MenuItem value="deep_regression">Deep regression</MenuItem>
              </Select>
            </FormControl>
            <TextField label="Plan name (optional)" value={planName} onChange={(event) => setPlanName(event.target.value)} sx={{ minWidth: { md: 240 } }} />
            <Button
              variant="contained"
              startIcon={<AddTaskOutlinedIcon />}
              disabled={!sourceRunId || importPlan.isPending}
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
              onClick={() => importPlan.mutate(sourceRunId)}
            >
              {importPlan.isPending ? "Opening…" : "Use this test set"}
            </Button>
          </Stack>
          {history.isLoading && <LinearProgress sx={{ mt: 2 }} />}
          {history.isError && !history.data && <Box sx={{ mt: 2 }}><LoadFailedAlert what="Test Design sets" onRetry={history.refetch} /></Box>}
          {history.data && completedRuns.length === 0 && <Alert severity="info" sx={{ mt: 2 }}>Create a test set in Test design first. Autopilot also sends its cases there.</Alert>}
          {importPlan.isError && <Alert severity="error" sx={{ mt: 2 }}>{apiErrorMessage(importPlan.error, "The test set could not be opened.")}</Alert>}
        </CardContent>
      </Card>

      {plans.isError && !plans.data && <Box sx={{ mb: 2 }}><LoadFailedAlert what="Execution plans" onRetry={plans.refetch} /></Box>}
      {plans.data && plans.data.length > 0 && (
        <Card variant="outlined" sx={{ mb: 2 }}>
          <CardContent>
            <Stack direction={{ xs: "column", md: "row" }} spacing={2} alignItems={{ md: "center" }}>
              <FormControl fullWidth>
                <InputLabel id="plan-label">Test plan</InputLabel>
                <Select labelId="plan-label" label="Test plan" value={planId} onChange={(event) => { openPlan(event.target.value); setPreflightSignature(""); }}>
                  <MenuItem value=""><em>Choose a plan</em></MenuItem>
                  {plans.data.map((item) => <MenuItem key={item.id} value={item.id} title={item.name || item.source_title || undefined}><Box sx={{ maxWidth: { xs: 260, md: 560 }, minWidth: 0, overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>{planTitle(item)} · {item.selected_automated_cases} cases · {new Date(item.created_at).toLocaleDateString()} · {PLAN_STATUS_LABELS[item.status] ?? item.status}</Box></MenuItem>)}
                </Select>
              </FormControl>
            </Stack>
          </CardContent>
        </Card>
      )}

      {startedRun && <Alert
        severity="success"
        sx={{ mb: 2 }}
        onClose={() => setStartedRun(null)}
        action={<Button color="inherit" size="small" onClick={() => navigate(`/reports?run=${startedRun.id}`)}>Watch the results</Button>}
      >
        Started {startedRun.total_tests} {startedRun.total_tests === 1 ? "case" : "cases"}. You can leave this page.
      </Alert>}
      {currentPlan && (
        <>
          <Card id="execution-target" variant="outlined" sx={{ mb: 2 }}>
            <CardContent>
              <Stack direction={{ xs: "column", md: "row" }} justifyContent="space-between" spacing={2} sx={{ mb: 2 }}>
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="h6" sx={{ fontWeight: 800 }}>{planTitle(currentPlan)}</Typography>
                  <Typography variant="body2" color="text.secondary">
                    {suggestion.data?.source === "last_run" ? "Filled in from the last run of this plan."
                      : suggestion.data?.source === "autopilot" ? "Filled in from Autopilot, which explored this app."
                        : "Choose what to test."} Change anything that is not right.
                  </Typography>
                </Box>
                <Button
                  size="large"
                  variant="contained"
                  startIcon={<PlayArrowIcon />}
                  disabled={!canExecute}
                  onClick={() => execute.mutate()}
                  sx={{ flexShrink: 0, alignSelf: { md: "flex-start" }, whiteSpace: "nowrap" }}
                >
                  {execute.isPending ? "Starting…" : preflight.isPending ? "Checking the cases…"
                    : !checked ? "Run tests" : readyCases.length === 1 ? "Run 1 ready case" : `Run ${readyCases.length} ready cases`}
                </Button>
              </Stack>
              <Grid container spacing={2} alignItems="flex-start">
                <Grid size={{ xs: 12, md: 3 }}>
                  <FormControl fullWidth size="small">
                    <InputLabel id="target-kind-label">What to test</InputLabel>
                    <Select labelId="target-kind-label" label="What to test" value={targetKind} onChange={(event) => chooseTargetKind(event.target.value as ExecutionTargetKind)}>
                      <MenuItem value="web">Website</MenuItem>
                      <MenuItem value="android">Android app</MenuItem>
                      <MenuItem value="ios">iPhone app</MenuItem>
                    </Select>
                  </FormControl>
                </Grid>
                {targetKind === "web" ? (
                  <Grid size={{ xs: 12, md: 5 }}><TextField fullWidth size="small" label="Website address" placeholder="https://staging.example.com" value={baseUrl} onChange={(event) => { setBaseUrl(event.target.value); setPreflightSignature(""); }} helperText="A public https address, such as your staging site." /></Grid>
                ) : (
                  <>
                    <Grid size={{ xs: 12, md: 4 }}>
                      <RepositoryAssetPicker
                        projectId={selectedProjectId}
                        value={appAssetId}
                        assets={mobileAssets.assets}
                        assetsLoading={mobileAssets.isLoading || mobileAssets.isFetching}
                        assetsError={mobileAssets.isError}
                        extensions={[targetKind === "ios" ? "ipa" : "apk"]}
                        cacheKey="execution-mobile-assets"
                        label="App file"
                        emptyLabel={`Upload a new ${targetKind === "ios" ? "IPA" : "APK"}`}
                        helperText=""
                        showSelectedDetails={false}
                        selectedAsset={selectedMobileAsset}
                        onChange={(value) => { setAppAssetId(value); setPreflightSignature(""); }}
                        onOpenRepository={() => navigate("/files")}
                      />
                    </Grid>
                    <Grid size={{ xs: 12, md: 2 }}>
                      <Button component="label" fullWidth size="small" variant="outlined" startIcon={<CloudUploadOutlinedIcon />} disabled={appUpload.isPending}>
                        {appUpload.isPending ? "Uploading…" : "Upload app"}
                        <input hidden type="file" accept={targetKind === "ios" ? ".ipa,application/octet-stream" : ".apk,application/vnd.android.package-archive"} onChange={onMobileFile} />
                      </Button>
                    </Grid>
                  </>
                )}
                <Grid size={{ xs: 12, md: targetKind === "web" ? 4 : 3 }}><TextField fullWidth size="small" label="Run name (optional)" value={runName} onChange={(event) => setRunName(event.target.value)} /></Grid>
                {targetKind !== "web" && <>
                  <Grid size={{ xs: 12, md: 3 }}>
                    <TextField fullWidth select size="small" label="Where to run" value={provider} onChange={(event) => {
                      setProvider(event.target.value as ExecutionProvider);
                      setLocalRunnerId("");
                      setDeviceName(event.target.value === "local_runner" ? "" : "Google Pixel 8");
                      setPreflightSignature("");
                    }}>
                      <MenuItem value="browserstack">Hosted phone (BrowserStack)</MenuItem>
                      {targetKind === "android" && <MenuItem value="local_runner">Phone on your laptop</MenuItem>}
                    </TextField>
                  </Grid>
                  {provider === "local_runner" ? (
                    <Grid size={{ xs: 12, md: 5 }}>
                      <Stack direction="row" spacing={1} alignItems="flex-start">
                        <TextField fullWidth select size="small" label="Phone"
                          value={pairedDevices.some((device) => device.value === `${localRunnerId}/${deviceName}`) ? `${localRunnerId}/${deviceName}` : ""}
                          helperText={runners.isError ? "The phones could not be loaded." : undefined}
                          onChange={(event) => {
                            const selected = pairedDevices.find((device) => device.value === event.target.value);
                            setLocalRunnerId(selected?.runnerId || "");
                            setDeviceName(selected?.serial || "");
                            setPreflightSignature("");
                          }}>
                          <MenuItem value="" disabled>{pairedDevices.length ? "Choose a phone" : "No phone is connected"}</MenuItem>
                          {pairedDevices.map((device) => <MenuItem value={device.value} key={device.value}>{device.label}</MenuItem>)}
                        </TextField>
                        <Button size="small" onClick={() => void runners.refetch()}>Refresh</Button>
                      </Stack>
                    </Grid>
                  ) : <>
                    <Grid size={{ xs: 12, md: 3 }}><TextField fullWidth size="small" label="Device name" value={deviceName} onChange={(event) => { setDeviceName(event.target.value); setPreflightSignature(""); }} placeholder={targetKind === "ios" ? "iPhone 15" : "Google Pixel 8"} /></Grid>
                    <Grid size={{ xs: 12, md: 2 }}><TextField fullWidth size="small" label="OS version" value={platformVersion} onChange={(event) => { setPlatformVersion(event.target.value); setPreflightSignature(""); }} placeholder={targetKind === "ios" ? "17" : "14.0"} /></Grid>
                  </>}
                  <Grid size={{ xs: 12 }}>
                    <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                      <FormControlLabel control={<Switch size="small" checked={noReset} onChange={(event) => { setNoReset(event.target.checked); setPreflightSignature(""); }} />} label="Keep the app's data between cases" />
                      <FormControlLabel control={<Switch size="small" checked={autoGrantPermissions} onChange={(event) => { setAutoGrantPermissions(event.target.checked); setPreflightSignature(""); }} />} label="Allow the app's permission requests" />
                    </Stack>
                  </Grid>
                </>}
              </Grid>
              {preflight.isPending && <LinearProgress sx={{ mt: 2 }} />}
              {nextStep && <Alert severity="info" sx={{ mt: 2 }}>{nextStep}</Alert>}
              {checked && readyCases.length > 0 && <Alert severity="success" sx={{ mt: 2 }}>
                {readyCases.length} of {selectedAutomated.length} selected cases can run now.
                {attentionCount > 0 && ` The other ${selectedAutomated.length - readyCases.length} stay out of the run until you deal with them below.`}
              </Alert>}
              {attention.length > 0 && <Box sx={{ mt: 2 }}>
                <Typography variant="subtitle1" fontWeight={800}>{attentionCount} {attentionCount === 1 ? "case needs" : "cases need"} you</Typography>
                <Stack spacing={1} sx={{ mt: 1 }}>
                  {attention.map((group) => <Box key={`${group.title}:${group.detail}`} sx={{ p: 1.5, border: "1px solid", borderColor: "divider", borderRadius: 2 }}>
                    <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5} alignItems={{ sm: "center" }}>
                      <Box sx={{ flex: 1, minWidth: 0 }}>
                        <Typography variant="body2" fontWeight={800}>{group.title} · {group.case_ids.length} {group.case_ids.length === 1 ? "case" : "cases"}</Typography>
                        <Typography variant="body2" color="text.secondary" sx={{ overflowWrap: "anywhere" }}>{group.detail}</Typography>
                      </Box>
                      <Button
                        size="small"
                        variant="outlined"
                        disabled={group.action === "prepare_steps" && (!canPrepare || prepareAutomation.isPending)}
                        onClick={() => attend(group)}
                        sx={{ flexShrink: 0 }}
                      >
                        {group.action === "prepare_steps" && prepareAutomation.isPending ? "Preparing…" : ATTENTION_BUTTONS[group.action] ?? "Open the case"}
                      </Button>
                    </Stack>
                    <Box component="details" sx={{ mt: 0.75, "& summary": { cursor: "pointer", typography: "caption", color: "text.secondary" } }}>
                      <summary>Show {group.cases.length === 1 ? "the case" : "the cases"}</summary>
                      <Box component="ul" sx={{ my: 0.5, pl: 2.5, maxHeight: 180, overflowY: "auto" }}>
                        {group.cases.map((title, index) => <Typography key={group.case_ids[index]} component="li" variant="caption">{title}</Typography>)}
                      </Box>
                    </Box>
                  </Box>)}
                </Stack>
              </Box>}
              {prepareAutomation.isPending && <LinearProgress sx={{ mt: 1 }} />}
              {prepareAutomation.isError && <Alert
                severity="error"
                sx={{ mt: 1 }}
                action={(prepareAutomation.error as AxiosError)?.response?.status === 409
                  ? <Button size="small" color="inherit" onClick={() => navigate("/autopilot")}>Open Autopilot</Button> : undefined}
              >
                {apiErrorMessage(prepareAutomation.error, "The steps could not be prepared.")}
              </Alert>}
              {selectedFixtureKeys.length > 0 && <Stack id="execution-test-data" spacing={1.25} sx={{ mt: 2 }}>
                <Typography variant="subtitle1" fontWeight={800}>Values to type during the test</Typography>
                {fixtures.isError && <Alert severity="error">Saved Test Data could not be loaded for this target.</Alert>}
                {fixtures.isSuccess && !fixtures.data.length && <Alert severity="info">No saved Test Data for this target yet. Enter a value below, or save inputs in Autopilot.</Alert>}
                {selectedFixtureKeys.map((key) => {
                  const existing = currentPlan.fixture_bindings?.[key];
                  const choices = (fixtures.data ?? []).flatMap((fixture) => fixture.parts.map((part) => ({
                    value: `${fixture.id}/${part}`, binding: { record_id: fixture.id, part },
                    label: `${fixture.label}${part === "value" ? "" : ` · ${part}`} · ${new Date(fixture.updated_at).toLocaleString()}`,
                  })));
                  const selectedValue = existing ? `${existing.record_id}/${existing.part}` : "";
                  return <Stack key={key} direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }}><TextField select fullWidth size="small" label={key.replaceAll("_", " ")}
                    value={choices.some((choice) => choice.value === selectedValue) ? selectedValue : ""}
                    helperText={existing && !choices.some((choice) => choice.value === selectedValue) ? "The saved binding is unavailable for this target." : undefined}
                    disabled={saveFixtures.isPending || fixtures.isFetching || inputDirty || selectionDirty || !["draft", "ready", "blocked"].includes(currentPlan.status)}
                    onChange={(event) => {
                      const next = { ...currentPlan.fixture_bindings };
                      const choice = choices.find((item) => item.value === event.target.value);
                      if (choice) next[key] = choice.binding;
                      else delete next[key];
                      saveFixtures.mutate(next);
                    }}>
                    <MenuItem value="">Choose Test Data</MenuItem>
                    {choices.map((choice) => <MenuItem key={choice.value} value={choice.value}>{choice.label}</MenuItem>)}
                  </TextField>
                    <NewFixtureValue
                      inputKey={key}
                      disabled={saveNewFixture.isPending || inputDirty || selectionDirty || !planEditable}
                      onSave={(value) => saveNewFixture.mutateAsync({ input_key: key, value })}
                    />
                  </Stack>;
                })}
                {saveNewFixture.isError && <Alert severity="error">{apiErrorMessage(saveNewFixture.error, "The Test Data value could not be saved.")}</Alert>}
                {saveFixtures.isError && <Alert severity="error">{apiErrorMessage(saveFixtures.error, "The Test Data binding could not be saved.")}</Alert>}
              </Stack>}
              {globalInputRequirements.length > 0 && <Box id="execution-details" sx={{ mt: 2 }}>
                <Typography variant="subtitle1" sx={{ fontWeight: 800 }}>Details to add</Typography>
                <Typography variant="body2" color="text.secondary" sx={{ mb: 1.5 }}>
                  Write the name of the account, data set or approval, such as <strong>qa-customer-01</strong>. Never write a password or a one-time code here.
                </Typography>
                <Stack spacing={1.25}>
                  {globalInputRequirements.map((requirement) => <TextField
                    key={requirement.key}
                    fullWidth
                    size="small"
                    label={requirement.label}
                    value={inputDraft[requirement.key] ?? ""}
                    onChange={(event) => {
                      setInputDraft((previous) => ({ ...previous, [requirement.key]: event.target.value }));
                      setInputDirty(true);
                      setPreflightSignature("");
                    }}
                    placeholder={requirement.category === "authentication" ? "For example: qa-customer-01" : requirement.category === "test_data" ? "For example: seeded-customer-01" : undefined}
                    helperText={`${requirement.description}${requirement.case_keys.length ? ` Affects ${requirement.case_keys.join(", ")}.` : ""}`}
                  />)}
                  <Box>
                    <Button
                      variant="outlined"
                      size="small"
                      startIcon={<SaveOutlinedIcon />}
                      disabled={!inputDirty || saveInputs.isPending}
                      onClick={() => saveInputs.mutate()}
                    >
                      {saveInputs.isPending ? "Saving…" : "Save details"}
                    </Button>
                  </Box>
                </Stack>
              </Box>}
              {saveInputs.isError && <Alert severity="error" sx={{ mt: 2 }}>{apiErrorMessage(saveInputs.error, "The setup references could not be saved.")}</Alert>}
              {uploadError && <Alert severity="error" sx={{ mt: 2 }}>{uploadError}</Alert>}
              {mobileAssets.isError && <Alert severity="warning" sx={{ mt: 2 }}>Stored mobile packages could not be loaded. You can retry the page or upload a new package.</Alert>}
              {preflight.isError && <Alert severity="error" sx={{ mt: 2 }} action={<Button size="small" color="inherit" onClick={() => preflight.mutate()}>Check again</Button>}>{apiErrorMessage(preflight.error, "The cases could not be checked.")}</Alert>}
              {execute.isError && <Alert severity="error" sx={{ mt: 2 }}>{apiErrorMessage(execute.error, "The run could not start.")}</Alert>}
            </CardContent>
          </Card>

          <Card variant="outlined" sx={{ mb: 2 }}>
            <CardContent>
              <Stack direction={{ xs: "column", md: "row" }} justifyContent="space-between" spacing={2}>
                <Box>
                  <Typography variant="h6" sx={{ fontWeight: 800 }}>Cases in this plan</Typography>
                  <Typography variant="body2" color="text.secondary">
                    {currentPlan.selected_cases} of {currentPlan.total_cases} selected, from <strong>{currentPlan.source_title || "Test Design"}</strong>{currentPlan.source_created_at ? ` · ${new Date(currentPlan.source_created_at).toLocaleString()}` : ""}. Later changes in Test design do not change this plan.
                  </Typography>
                  {sourceRun?.source_document_analysis_id && <Chip size="small" label="Document Intelligence baseline" variant="outlined" clickable onClick={() => navigate("/documents")} sx={{ mt: 0.75 }} />}
                </Box>
                <Button onClick={() => setCasesOpen((open) => !open)} aria-expanded={casesOpen} sx={{ flexShrink: 0, alignSelf: { md: "flex-start" } }}>{casesOpen ? "Hide cases" : "See or change cases"}</Button>
              </Stack>
              <Collapse in={casesOpen} unmountOnExit>
              <Divider sx={{ my: 2 }} />
              <Stack direction={{ xs: "column", sm: "row" }} spacing={1.5} sx={{ mb: 2 }}>
                <TextField size="small" label="Search cases" value={caseSearch} onChange={(event) => setCaseSearch(event.target.value)} />
                <FormControl size="small" sx={{ minWidth: 180 }}>
                  <InputLabel id="case-filter-label">Show</InputLabel>
                  <Select labelId="case-filter-label" label="Show" value={caseFilter} onChange={(event) => setCaseFilter(event.target.value)}>
                    <MenuItem value="all">All cases</MenuItem>
                    <MenuItem value="selected">Selected cases</MenuItem>
                    <MenuItem value="automation">Cases that can be automated</MenuItem>
                    <MenuItem value="blocked">Needs attention</MenuItem>
                  </Select>
                </FormControl>
                <Button size="small" onClick={() => {
                  const next = { ...selection };
                  currentCases.forEach((item) => { next[item.id] = item.is_automation_candidate; });
                  setSelection(next);
                  setSelectionDirty(true);
                }}>Select all that can be automated</Button>
                <Button size="small" onClick={() => { setSelection(Object.fromEntries(currentCases.map((item) => [item.id, false]))); setSelectionDirty(true); }}>Clear selection</Button>
                <Box sx={{ flex: 1 }} />
                {selectedManual.length > 0 && <Button variant="outlined" startIcon={<FactCheckOutlinedIcon />} disabled={selectionDirty} onClick={() => setRecordingManual(true)}>
                  Record manual results
                </Button>}
                <Button variant="outlined" startIcon={<RuleOutlinedIcon />} disabled={saveSelection.isPending} onClick={() => saveSelection.mutate(undefined)}>
                  {saveSelection.isPending ? "Saving…" : "Save selection"}
                </Button>
              </Stack>
              {saveSelection.isError && <Alert severity="error" sx={{ mb: 2 }}>{apiErrorMessage(saveSelection.error, "The case selection could not be saved.")}</Alert>}
              {selectionDirty && <Alert severity="info" sx={{ mb: 2 }}>You have unsaved case changes. Save the selection before you run.</Alert>}
              {manualRun && <Alert severity="success" sx={{ mb: 2 }} onClose={() => setManualRun(null)} action={<Button color="inherit" size="small" onClick={() => navigate(`/reports?run=${manualRun.id}`)}>Open report</Button>}>
                Saved {manualRun.total_tests} manual result{manualRun.total_tests === 1 ? "" : "s"}.
              </Alert>}
              <Stack spacing={1.25}>
                {caseGroups.map(([group, items]) => <Box key={group}>
                  <Stack direction="row" spacing={1} alignItems="center" sx={{ mb: 0.75 }}><Typography variant="subtitle2" sx={{ fontWeight: 800, textTransform: "capitalize" }}>{group.replace(/[_-]/g, " ")}</Typography><Chip size="small" label={`${items.length} ${items.length === 1 ? "case" : "cases"}`} /></Stack>
                  <Stack spacing={0.8}>
                    {items.map((item: ExecutionPlanCase) => {
                      const selected = Boolean(selection[item.id]);
                      const mode = modes[item.id] ?? item.execution_mode;
                      return <Box key={item.id} sx={{ border: "1px solid", borderColor: selected ? "primary.main" : "divider", borderRadius: 2, p: 1.1, bgcolor: selected ? "action.selected" : "background.paper" }}>
                        <Stack direction={{ xs: "column", md: "row" }} spacing={1.25} alignItems={{ md: "center" }}>
                          <Checkbox checked={selected} onChange={(event) => { setSelection((previous) => ({ ...previous, [item.id]: event.target.checked })); setSelectionDirty(true); }} inputProps={{ "aria-label": `Select ${item.test_case_key}` }} />
                          <Box sx={{ flex: 1, minWidth: 0 }}>
                            <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
                              <Typography fontWeight={800}>{item.test_case_key}</Typography>
                              <Chip size="small" label={item.test_type.replace(/_/g, " ")} />
                              <Chip size="small" label={`Risk: ${item.risk_level}`} color={item.risk_level === "high" ? "error" : "default"} variant="outlined" />
                              {item.is_automation_candidate && <Chip size="small" label="Can be automated" color="primary" variant="outlined" />}
                            </Stack>
                            <Typography variant="body2" sx={{ mt: 0.25 }}>{item.scenario}</Typography>
                            {selected && item.blocker_reason && <Typography variant="caption" color="warning.main">{attention.find((group) => group.case_ids.includes(item.id))?.title ?? item.blocker_reason}</Typography>}
                          </Box>
                          {selected && <FormControl size="small" sx={{ minWidth: 145 }}>
                            <InputLabel id={`mode-${item.id}`}>Mode</InputLabel>
                            <Select labelId={`mode-${item.id}`} label="Mode" value={mode} onChange={(event) => { setModes((previous) => ({ ...previous, [item.id]: event.target.value as "automated" | "manual" })); setSelectionDirty(true); }}>
                              <MenuItem value="automated">Automated</MenuItem>
                              <MenuItem value="manual">Manual review</MenuItem>
                            </Select>
                          </FormControl>}
                          <Chip size="small" label={selected ? READINESS_LABELS[item.readiness] ?? item.readiness : "Not selected"} color={selected ? readinessColor(item.readiness) : "default"} variant="outlined" />
                          {selected && <Button
                            size="small"
                            variant="text"
                            startIcon={<EditOutlinedIcon />}
                            onClick={() => openCaseEditor(item)}
                            sx={{ whiteSpace: "nowrap" }}
                          >
                            Edit
                          </Button>}
                        </Stack>
                      </Box>;
                    })}
                  </Stack>
                </Box>)}
                {!caseGroups.length && <Alert severity="info">No imported cases match this filter.</Alert>}
              </Stack>
              </Collapse>
            </CardContent>
          </Card>
        </>
      )}

      <Card variant="outlined">
        <CardContent>
          <Stack direction={{ xs: "column", md: "row" }} justifyContent="space-between" alignItems={{ md: "center" }} spacing={2} sx={{ mb: 1.5 }}>
            <Box>
              <Typography variant="h6" sx={{ fontWeight: 800 }}>Recent execution runs</Typography>
              <Typography variant="body2" color="text.secondary">A compact history of this project. Open any run for the full report, evidence and timeline.</Typography>
            </Box>
            <Button variant="outlined" endIcon={<OpenInNewOutlinedIcon />} onClick={() => navigate("/reports")}>Open Test reports</Button>
          </Stack>
          <Stack direction={{ xs: "column", sm: "row" }} spacing={1} sx={{ mb: 1.5 }}>
            <TextField size="small" value={runSearch} onChange={(event) => setRunSearch(event.target.value)} placeholder="Search runs or targets" InputProps={{ startAdornment: <SearchOutlinedIcon sx={{ mr: 0.75, color: "text.secondary" }} /> }} sx={{ minWidth: { sm: 260 } }} />
            <FormControl size="small" sx={{ minWidth: 150 }}>
              <InputLabel id="execution-run-filter">Status</InputLabel>
              <Select labelId="execution-run-filter" label="Status" value={runFilter} onChange={(event) => setRunFilter(event.target.value)}>
                <MenuItem value="all">All statuses</MenuItem>
                <MenuItem value="running">Running</MenuItem>
                <MenuItem value="queued">Queued</MenuItem>
                <MenuItem value="completed">Completed</MenuItem>
                <MenuItem value="failed">Failed</MenuItem>
                <MenuItem value="cancelled">Cancelled</MenuItem>
              </Select>
            </FormControl>
            {runs.isFetching && <LinearProgress sx={{ flex: 1, alignSelf: "center" }} />}
          </Stack>
          {runs.isError && !runs.data && <LoadFailedAlert what="Execution runs" onRetry={runs.refetch} />}
          {runs.data && !filteredExecutionRuns.length && <Alert severity="info">No execution runs match the current filter.</Alert>}
          <Stack spacing={0.8} sx={{ maxHeight: 300, overflowY: "auto" }}>
            {filteredExecutionRuns.map((run) => <Box key={run.id} onClick={() => navigate(`/reports?run=${run.id}`)} sx={{ p: 1.1, border: "1px solid", borderColor: "divider", borderRadius: 2, cursor: "pointer", transition: "border-color .15s, background-color .15s", "&:hover": { borderColor: "primary.main", bgcolor: "action.hover" } }}>
              <Stack direction={{ xs: "column", sm: "row" }} spacing={1} alignItems={{ sm: "center" }}>
                <Box sx={{ minWidth: 0, flex: 1 }}><Typography variant="body2" fontWeight={800} noWrap>{run.name}</Typography><Typography variant="caption" color="text.secondary" noWrap>{executionTargetLabel(run, phoneName)} · {run.provider}</Typography></Box>
                <Chip size="small" {...executionOutcome(run)} />
                <Typography variant="caption" sx={{ whiteSpace: "nowrap" }}>{run.passed_tests}/{run.total_tests} passed</Typography>
                <Typography variant="caption" color="text.secondary" sx={{ whiteSpace: "nowrap" }}>{executionRunDate(run)}</Typography>
                <Button size="small" onClick={(event) => { event.stopPropagation(); navigate(`/reports?run=${run.id}`); }}>View</Button>
              </Stack>
            </Box>)}
          </Stack>
          {runs.isLoading && <LinearProgress sx={{ mt: 1.5 }} />}
          {!runs.isLoading && !filteredExecutionRuns.length && planRuns.length === 0 && <Typography variant="caption" color="text.secondary" sx={{ display: "block", mt: 1 }}>Runs appear here after you start one.</Typography>}
        </CardContent>
      </Card>
      {recordingManual && currentPlan && <ManualResultsDialog
        planId={currentPlan.id}
        projectId={selectedProjectId}
        cases={selectedManual}
        onClose={() => setRecordingManual(false)}
        onSaved={(run) => { setRecordingManual(false); setManualRun(run); }}
      />}
      <Dialog open={Boolean(caseEditor)} onClose={() => { if (!saveSelection.isPending) setCaseEditor(null); }} fullWidth maxWidth="md">
        <DialogTitle>Edit case</DialogTitle>
        <DialogContent dividers>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
            Write one step on each line. To let QTXpert write the steps from what Autopilot saw in the app, close this and choose Prepare the steps.
          </Typography>
          <Stack spacing={2}>
            <TextField
              autoFocus
              fullWidth
              multiline
              minRows={5}
              label="Steps"
              value={caseEditor?.steps ?? ""}
              onChange={(event) => setCaseEditor((previous) => previous ? { ...previous, steps: event.target.value } : previous)}
              helperText={caseEditor?.automation.trim() ? "This case runs its prepared steps. Changes here are for people who read it." : undefined}
            />
            <TextField
              fullWidth
              multiline
              minRows={2}
              label="Expected result"
              value={caseEditor?.expectedResult ?? ""}
              onChange={(event) => setCaseEditor((previous) => previous ? { ...previous, expectedResult: event.target.value } : previous)}
            />
            <Box component="details" sx={{ "& summary": { cursor: "pointer", typography: "body2", color: "text.secondary" } }}>
            <summary>Advanced: test data and prepared steps</summary>
            <Stack spacing={2} sx={{ mt: 2 }}>
            <Typography variant="caption" color="text.secondary">
              Steps that run without preparing: navigate, click, fill and assert-text on a website; also launch, tap, back and assert-visible on a phone.
            </Typography>
            <TextField
              fullWidth
              multiline
              minRows={3}
              label="Test data (JSON, optional)"
              value={caseEditor?.testData ?? ""}
              onChange={(event) => setCaseEditor((previous) => previous ? { ...previous, testData: event.target.value } : previous)}
              placeholder={'{\n  "account_reference": "qa-customer-01"\n}'}
              helperText="Use references or synthetic values only. Passwords, tokens, and OTPs are rejected and never stored."
            />
            <TextField
              fullWidth multiline minRows={3}
              label="Prepared steps (JSON)"
              value={caseEditor?.automation ?? ""}
              onChange={(event) => setCaseEditor((previous) => previous ? { ...previous, automation: event.target.value } : previous)}
              helperText="Use target_kind and structured steps. Fill steps reference saved Test Data by input_key."
            />
            </Stack>
            </Box>
            {caseEditorError && <Alert severity="error">{caseEditorError}</Alert>}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setCaseEditor(null)} disabled={saveSelection.isPending}>Cancel</Button>
          <Button variant="contained" startIcon={<SaveOutlinedIcon />} onClick={saveCaseEditor} disabled={saveSelection.isPending}>
            {saveSelection.isPending ? "Saving…" : "Save"}
          </Button>
        </DialogActions>
      </Dialog>
    </Box>
  );
}


