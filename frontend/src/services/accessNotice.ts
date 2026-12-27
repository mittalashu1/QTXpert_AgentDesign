import type { AxiosError } from "axios";
import { apiErrorMessage } from "@/services/apiError";

const ACCESS_REFUSED_EVENT = "qtxpert:access-refused";

/** Tell the person when the server refuses an action because of their role. */
export function announceRefusal(reason: unknown) {
  if ((reason as AxiosError)?.response?.status !== 403) return;
  window.dispatchEvent(new CustomEvent(ACCESS_REFUSED_EVENT, {
    detail: apiErrorMessage(reason, "Your role cannot do this. Ask an administrator for access."),
  }));
}

export function onAccessRefused(listener: (message: string) => void) {
  const handle = (event: Event) => listener((event as CustomEvent<string>).detail);
  window.addEventListener(ACCESS_REFUSED_EVENT, handle);
  return () => window.removeEventListener(ACCESS_REFUSED_EVENT, handle);
}
