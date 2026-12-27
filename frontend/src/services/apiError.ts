import type { AxiosError } from "axios";

interface ValidationIssue {
  loc?: unknown;
  msg?: unknown;
}

function issueText(issue: ValidationIssue): string {
  if (typeof issue?.msg !== "string") return "";
  const text = issue.msg.replace(/^Value error, /, "").replace(/^(String|Input) /, "").replace(/\.$/, "");
  const field = Array.isArray(issue.loc) ? issue.loc[issue.loc.length - 1] : undefined;
  if (typeof field !== "string" || field === "body") return text;
  const label = field.replaceAll("_", " ");
  return `${label.charAt(0).toUpperCase()}${label.slice(1)}: ${text}`;
}

/**
 * The server sends `detail` as text for most errors, but as a list of issues
 * when it rejects a form. Always returns text, so it is safe to render.
 */
export function apiErrorMessage(reason: unknown, fallback: string): string {
  const detail = (reason as AxiosError<{ detail?: unknown }>)?.response?.data?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail)) {
    const issues = detail.map(issueText).filter(Boolean);
    if (issues.length) return `${issues.join(". ")}.`;
  }
  return fallback;
}
