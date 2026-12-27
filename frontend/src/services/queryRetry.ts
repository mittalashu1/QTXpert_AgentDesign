import type { AxiosError } from "axios";

// The server counts requests over the last minute, so these waits together outlast one minute.
const BUSY_WAITS_MS = [5_000, 10_000, 20_000, 30_000];

const isBusy = (reason: unknown) => (reason as AxiosError)?.response?.status === 429;

/** Wait for the request limit to clear. Try any other failure once more. */
export function retryQuery(failures: number, reason: unknown) {
  return failures < (isBusy(reason) ? BUSY_WAITS_MS.length : 1);
}

export function retryDelay(failures: number, reason: unknown) {
  return isBusy(reason) ? BUSY_WAITS_MS[failures] : 1_000;
}
