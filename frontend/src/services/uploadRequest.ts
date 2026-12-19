import type { AxiosRequestConfig } from "axios";
import { apiClient } from "@/services/apiClient";

const UPLOAD_IDLE_MS = 300_000;
const STORAGE_CONFIRMATION_MS = 660_000;

export type UploadProgress = { phase: "uploading" | "saving"; percent?: number };

export class UploadRequestTimeout extends Error {}

export async function postUpload<T>(
  path: string,
  form: FormData,
  headers?: AxiosRequestConfig["headers"],
  onProgress?: (progress: UploadProgress) => void,
) {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  let timeoutError: UploadRequestTimeout | undefined;
  let lastLoaded = 0;
  const watch = (duration: number, message: string) => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      timeoutError = new UploadRequestTimeout(message);
      controller.abort();
    }, duration);
  };
  const stalled = "The upload stopped transferring. Check your connection and retry.";
  watch(UPLOAD_IDLE_MS, stalled);
  onProgress?.({ phase: "uploading" });
  try {
    return await apiClient.post<T>(path, form, {
      headers,
      timeout: 0,
      signal: controller.signal,
      onUploadProgress: ({ loaded, total }) => {
        if (loaded <= lastLoaded) return;
        lastLoaded = loaded;
        if (total && loaded >= total) {
          watch(STORAGE_CONFIRMATION_MS, "Timed out waiting for storage to confirm the uploaded file.");
          onProgress?.({ phase: "saving" });
        } else {
          watch(UPLOAD_IDLE_MS, stalled);
          onProgress?.({ phase: "uploading", percent: total ? Math.floor(100 * loaded / total) : undefined });
        }
      },
    });
  } catch (error) {
    throw timeoutError ?? error;
  } finally {
    clearTimeout(timer);
  }
}
