const STORAGE_KEY = "qtxpert-selected-project";

// Each tab keeps its own project, so work in one tab cannot land in the project
// that another tab has open. A new tab starts on the last project chosen anywhere.
export function storedProjectId() {
  if (typeof window === "undefined") return "";
  const own = window.sessionStorage.getItem(STORAGE_KEY);
  if (own) return own;
  const latest = window.localStorage.getItem(STORAGE_KEY) || "";
  if (latest) window.sessionStorage.setItem(STORAGE_KEY, latest);
  return latest;
}

export function storeProjectId(projectId: string) {
  window.sessionStorage.setItem(STORAGE_KEY, projectId);
  window.localStorage.setItem(STORAGE_KEY, projectId);
}

export function forgetProjectId() {
  window.sessionStorage.removeItem(STORAGE_KEY);
  window.localStorage.removeItem(STORAGE_KEY);
}
