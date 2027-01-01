import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button, Chip, Typography } from "@mui/material";
import { jiraQuery } from "@/services/jira";
import { defectsApi } from "@/services/api";
import { apiErrorMessage } from "@/services/apiError";
import type { Defect } from "@/types/domain";

/** A logged defect: its Jira issue, or a button that creates one. */
export default function DefectIssue({ defect, onSent }: { defect: Defect; onSent: () => void }) {
  const { data: jira } = useQuery(jiraQuery);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");

  const send = async () => {
    setBusy(true); setProblem("");
    try {
      await defectsApi.sendToJira(defect.id);
      onSent();
    } catch (reason) {
      setProblem(apiErrorMessage(reason, "The defect could not be sent to Jira."));
    } finally { setBusy(false); }
  };

  if (defect.external_issue_url) return <Chip size="small" color="error" variant="outlined" clickable component="a"
    href={defect.external_issue_url} target="_blank" rel="noreferrer" label={`Jira ${defect.external_issue_key}`} />;
  return <>
    <Chip size="small" color="error" variant="outlined" label={defect.defect_key} />
    {jira?.connected && <Button size="small" disabled={busy} onClick={(event) => { event.stopPropagation(); void send(); }}>
      {busy ? "Sending…" : "Send to Jira"}</Button>}
    {problem && <Typography variant="caption" color="error">{problem}</Typography>}
  </>;
}
