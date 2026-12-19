import axios from "axios";
import { apiClient } from "@/services/apiClient";
import { postUpload, UploadRequestTimeout, type UploadProgress } from "@/services/uploadRequest";

const START_CONFIRMATION_MS = 660_000;

export async function startAutopilotAnalysis<T>(
  path: string,
  body: FormData | Record<string, unknown>,
  options: {
    projectId: string;
    onUploadProgress?: (progress: UploadProgress) => void;
    onRecovery?: () => void;
  },
): Promise<T> {
  const requestId = globalThis.crypto?.randomUUID?.();
  const headers = requestId ? { "X-QTXpert-Analysis-Request-Id": requestId } : undefined;
  try {
    const response = body instanceof FormData && body.has("file")
      ? await postUpload<T>(path, body, headers, options.onUploadProgress)
      : await apiClient.post<T>(path, body, { headers, timeout: START_CONFIRMATION_MS });
    return response.data;
  } catch (error) {
    const lostResponse = axios.isAxiosError(error) && (
      !error.response || [408, 502, 504].includes(error.response.status)
    );
    if (!lostResponse && !(error instanceof UploadRequestTimeout)) throw error;

    // The server might have committed the job before the connection dropped.
    // Look up this request only. Repeating the POST can start a second run.
    if (requestId) {
      options.onRecovery?.();
      for (const delay of [0, 1500, 3000]) {
        if (delay) await new Promise((resolve) => setTimeout(resolve, delay));
        try {
          const { data } = await apiClient.get<T | null>(`/autopilot/jobs/by-request/${requestId}`, {
            params: { project_id: options.projectId },
            timeout: 8000,
          });
          if (data) return data;
        } catch {
          // A connection interruption can also affect the status check.
        }
      }
    }
    const detail = error instanceof UploadRequestTimeout ? `${error.message} ` : "";
    throw new Error(`${detail}Check Saved analyses for your run before retrying.`, { cause: error });
  }
}
