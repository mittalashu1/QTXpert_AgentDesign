import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, Link, Stack, TextField, Typography } from "@mui/material";
import { settingsApi } from "@/services/api";
import { jiraQuery } from "@/services/jira";
import { apiErrorMessage } from "@/services/apiError";
import type { JiraConnection } from "@/types/domain";

/** Connect Jira Cloud. Saving also checks the details with Jira, and creates nothing there. */
export default function JiraConnectionForm({ canManage }: { canManage: boolean }) {
  const queryClient = useQueryClient();
  const { data: jira } = useQuery(jiraQuery);
  const [open, setOpen] = useState(false);
  const [form, setForm] = useState({ site: "", email: "", api_token: "", project_key: "" });
  const [problem, setProblem] = useState("");

  useEffect(() => {
    if (jira?.saved) setForm({ site: jira.site || "", email: jira.email || "", api_token: "", project_key: jira.project_key || "" });
  }, [jira]);

  const settled = {
    onSuccess: (answer: JiraConnection) => {
      setProblem("");
      queryClient.setQueryData(jiraQuery.queryKey, answer);
      if (answer.connected) setOpen(false);
      void queryClient.invalidateQueries({ queryKey: ["settings-overview"] });
    },
    onError: (reason: unknown) => setProblem(apiErrorMessage(reason, "Jira could not be connected.")),
  };
  const save = useMutation({ mutationFn: () => settingsApi.connectJira(form).then((response) => response.data), ...settled });
  const test = useMutation({ mutationFn: () => settingsApi.testJira().then((response) => response.data), ...settled });
  const remove = useMutation({
    mutationFn: () => settingsApi.disconnectJira().then((): JiraConnection => ({ connected: false, saved: false })), ...settled,
  });
  const busy = save.isPending || test.isPending || remove.isPending;
  const field = (name: keyof typeof form) => ({
    value: form[name], size: "small" as const, fullWidth: true,
    onChange: (event: { target: { value: string } }) => setForm({ ...form, [name]: event.target.value }),
  });
  const complete = form.site.trim() && form.email.trim() && form.project_key.trim() && (form.api_token.trim() || jira?.saved);

  return <Stack spacing={1.5}>
    {jira?.connected && <Alert severity="success">
      Connected to {jira.project_name} ({jira.project_key}). Use “Send to Jira” on a failed case to create an issue there.
    </Alert>}
    {(problem || (jira?.saved && jira.problem)) && <Alert severity="error">{problem || jira?.problem}</Alert>}
    {open && <Box component="form" autoComplete="off" onSubmit={(event) => { event.preventDefault(); if (complete) save.mutate(); }}>
      <Stack spacing={1.5}>
        <TextField {...field("site")} label="Jira address" placeholder="https://your-company.atlassian.net" />
        <TextField {...field("email")} label="Email of the Jira account" type="email" />
        <TextField {...field("api_token")} label="API token" type="password" autoComplete="new-password"
          helperText={jira?.saved ? "Leave empty to keep the saved token." : undefined} />
        <Typography variant="caption" color="text.secondary">
          Create a token on <Link href="https://id.atlassian.com/manage-profile/security/api-tokens" target="_blank" rel="noreferrer">
            your Atlassian account page</Link>. QTXpert stores it encrypted and never shows it again.
        </Typography>
        <TextField {...field("project_key")} label="Project key" placeholder="QA" helperText="The part before the number in an issue such as QA-123." />
        <Stack direction="row" spacing={1}>
          <Button type="submit" size="small" variant="contained" disabled={busy || !complete}>{save.isPending ? "Checking with Jira…" : "Save and check"}</Button>
          <Button size="small" onClick={() => setOpen(false)} disabled={busy}>Cancel</Button>
        </Stack>
      </Stack>
    </Box>}
    {!open && <Stack direction="row" spacing={1}>
      <Button size="small" variant={jira?.saved ? "outlined" : "contained"} disabled={!canManage || busy} onClick={() => { setProblem(""); setOpen(true); }}>
        {jira?.saved ? "Change" : "Connect"}</Button>
      {jira?.saved && canManage && <>
        <Button size="small" disabled={busy} onClick={() => test.mutate()}>{test.isPending ? "Checking…" : "Check again"}</Button>
        <Button size="small" color="error" disabled={busy} onClick={() => remove.mutate()}>Disconnect</Button>
      </>}
    </Stack>}
  </Stack>;
}
