import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { apiClient } from "@/services/apiClient";
import type { TestDataSelection } from "@/components/AutopilotTestDataPicker";

export interface AutopilotRunDraft {
  run_instructions: string;
  document_asset_ids: string[];
  test_data_selection: TestDataSelection;
  reuse_existing_test_data: boolean;
}

export function autopilotDraftTarget(platform: "android" | "ios" | "web", uploadId: string, file: File | null, url: string) {
  if (platform !== "web") return uploadId ? `${platform}:asset:${uploadId}` : file ? `${platform}:file:${file.name}` : "";
  try {
    const parsed = new URL(url.includes("://") ? url : `https://${url}`);
    return `${platform}:${parsed.origin}${parsed.pathname}`.slice(0, 2048);
  } catch {
    return "";
  }
}

export function useAutopilotRunDraft(projectId: string | null | undefined, target: string, apply: (draft: AutopilotRunDraft) => void) {
  const queryClient = useQueryClient();
  const queryKey = ["autopilot-run-draft", projectId, target];
  const key = JSON.stringify(queryKey);
  const params = { project_id: projectId, target };
  const applyRef = useRef(apply);
  applyRef.current = apply;
  const dirty = useRef(new Set<string>());
  const timers = useRef(new Map<string, { timer: number; flush: () => void }>());
  const writes = useRef(new Map<string, Promise<void>>());
  const [failure, setFailure] = useState("");
  const draft = useQuery({
    queryKey, enabled: Boolean(projectId && target), refetchOnWindowFocus: false,
    queryFn: async () => (await apiClient.get<AutopilotRunDraft | null>("/autopilot/run-setup-draft", { params })).data,
  });
  useEffect(() => {
    if (draft.data && !dirty.current.has(key)) applyRef.current(draft.data);
  }, [draft.data, key]);

  const save = (snapshot: AutopilotRunDraft, debounce = false) => {
    if (!projectId || !target) return;
    dirty.current.add(key);
    const prior = timers.current.get(key);
    if (prior) window.clearTimeout(prior.timer);
    const flush = () => {
      timers.current.delete(key);
      const put = async () => {
        try {
          const { data } = await apiClient.put<AutopilotRunDraft>("/autopilot/run-setup-draft", snapshot, { params });
          queryClient.setQueryData(queryKey, data);
          setFailure((current) => current === key ? "" : current);
        } catch {
          setFailure(key);
        }
      };
      const write = (writes.current.get(key) ?? Promise.resolve()).then(put);
      writes.current.set(key, write);
      void write.finally(() => { if (writes.current.get(key) === write) writes.current.delete(key); });
    };
    if (debounce) timers.current.set(key, { timer: window.setTimeout(flush, 500), flush });
    else flush();
  };
  const flush = () => {
    const pending = timers.current.get(key);
    if (pending) {
      window.clearTimeout(pending.timer);
      pending.flush();
    }
  };
  return { save, flush, failed: failure === key };
}
