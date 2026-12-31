import axios from "axios";
import { apiClient } from "@/services/apiClient";

export function isTemporaryAutopilotError(error: unknown): boolean {
  if (!axios.isAxiosError(error) || error.code === "ERR_CANCELED") return false;
  const status = error.response?.status;
  return status == null || [408, 425, 429, 500, 502, 503, 504].includes(status);
}

function wait(milliseconds: number) {
  return new Promise<void>((resolve) => setTimeout(resolve, milliseconds));
}

const READ_DELAYS = [1000, 2500, 5000];
// A server that restarts needs about a minute. Nothing was started yet, so
// the reads before a run can wait for it.
export const START_READ_DELAYS = [...READ_DELAYS, 10_000, 20_000, 30_000];

export async function readAutopilotWithRetry<T>(
  read: () => Promise<T>, onRetry?: () => void, delays: number[] = READ_DELAYS,
): Promise<T> {
  for (const delay of delays) {
    try {
      return await read();
    } catch (error) {
      if (!isTemporaryAutopilotError(error)) throw error;
      onRetry?.();
      await wait(delay);
    }
  }
  return read();
}

export class AutopilotRequestUnconfirmed extends Error {
  constructor(message: string, readonly requestId?: string) {
    super(message);
  }
}

export async function startAutopilotOperation<T>(
  path: string,
  payload: Record<string, unknown>,
  options: {
    timeout: number;
    lookup: (requestId: string) => Promise<{ value?: T | null; active?: boolean }>;
    onReconnect: () => void;
    unconfirmedMessage: string;
    stopWaiting?: () => boolean;
  },
): Promise<T> {
  const requestId = globalThis.crypto?.randomUUID?.();
  try {
    const response = await apiClient.post<T>(path, payload, {
      headers: requestId ? { "X-QTXpert-Run-Request-Id": requestId } : undefined,
      timeout: options.timeout,
    });
    return response.data;
  } catch (error) {
    if (!isTemporaryAutopilotError(error)) throw error;
  }
  if (!requestId) throw new AutopilotRequestUnconfirmed(options.unconfirmedMessage);

  // A request can be committed before its response is lost. Only read the
  // saved operation here. Reposting it can start another device journey.
  options.onReconnect();
  const started = Date.now();
  let deadline = started + 30_000;
  let delay = 1500;
  while (Date.now() < deadline && !options.stopWaiting?.()) {
    try {
      const { value, active } = await options.lookup(requestId);
      if (value != null) return value;
      if (active) deadline = Math.max(deadline, started + options.timeout);
    } catch (error) {
      if (!isTemporaryAutopilotError(error)) throw error;
    }
    await wait(delay);
    delay = Math.min(8000, delay * 2);
  }
  throw new AutopilotRequestUnconfirmed(options.unconfirmedMessage, requestId);
}
