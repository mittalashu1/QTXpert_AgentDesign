import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Alert, Box, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, TextField, ToggleButton,
  ToggleButtonGroup, Typography,
} from "@mui/material";
import { executionPlansApi } from "@/services/api";
import { apiErrorMessage } from "@/services/apiError";
import type { ExecutionPlanCase, ExecutionRun, ManualCaseResult } from "@/types/domain";

type Draft = { status: ManualCaseResult["status"] | null; note: string };

const EMPTY: Draft = { status: null, note: "" };

/** Record what a person found when they ran a plan's manual cases themselves. */
export default function ManualResultsDialog({ planId, projectId, cases, onClose, onSaved }: {
  planId: string;
  projectId: string;
  cases: ExecutionPlanCase[];
  onClose: () => void;
  onSaved: (run: ExecutionRun) => void;
}) {
  const queryClient = useQueryClient();
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const draftOf = (id: string) => drafts[id] ?? EMPTY;
  const change = (id: string, next: Partial<Draft>) => setDrafts((all) => ({ ...all, [id]: { ...(all[id] ?? EMPTY), ...next } }));
  const results = cases.flatMap((item): ManualCaseResult[] => {
    const { status, note } = draftOf(item.id);
    return status ? [{ case_id: item.id, status, note: note.trim() }] : [];
  });
  const missingNote = results.some((item) => item.status !== "passed" && !item.note);

  const save = useMutation({
    mutationFn: () => executionPlansApi.recordManualResults(planId, results).then((response) => response.data),
    onSuccess: (run) => {
      void queryClient.invalidateQueries({ queryKey: ["executions", projectId] });
      void queryClient.invalidateQueries({ queryKey: ["dashboard", projectId] });
      onSaved(run);
    },
  });

  return (
    <Dialog open onClose={() => { if (!save.isPending) onClose(); }} fullWidth maxWidth="md">
      <DialogTitle>Record manual results</DialogTitle>
      <DialogContent dividers>
        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>
          Choose a result for each case that you ran. Cases without a result are left out. Your results are saved as one run in Test reports.
        </Typography>
        <Stack spacing={1.5}>
          {cases.map((item) => {
            const draft = draftOf(item.id);
            const needsNote = draft.status !== null && draft.status !== "passed";
            return (
              <Box key={item.id} sx={{ border: "1px solid", borderColor: "divider", borderRadius: 2, p: 1.5 }}>
                <Typography fontWeight={800}>{item.test_case_key}</Typography>
                <Typography variant="body2">{item.scenario}</Typography>
                {item.steps.length > 0 && <Box component="ol" sx={{ my: 0.75, pl: 2.5, typography: "body2", color: "text.secondary" }}>
                  {item.steps.map((step, index) => <li key={index}>{String(step)}</li>)}
                </Box>}
                <Typography variant="body2" color="text.secondary">Expected: {item.expected_result}</Typography>
                <Stack direction={{ xs: "column", sm: "row" }} spacing={1.25} sx={{ mt: 1.25 }} alignItems={{ sm: "flex-start" }}>
                  <ToggleButtonGroup
                    exclusive size="small" value={draft.status} aria-label={`Result for ${item.test_case_key}`}
                    onChange={(_, status: Draft["status"]) => change(item.id, { status })}
                  >
                    <ToggleButton value="passed" color="success">Passed</ToggleButton>
                    <ToggleButton value="failed" color="error">Failed</ToggleButton>
                    <ToggleButton value="blocked" color="warning">Blocked</ToggleButton>
                  </ToggleButtonGroup>
                  <TextField
                    size="small" fullWidth multiline label={needsNote ? "What happened?" : "Note (optional)"} required={needsNote}
                    value={draft.note} onChange={(event) => change(item.id, { note: event.target.value })}
                  />
                </Stack>
              </Box>
            );
          })}
        </Stack>
        {save.isError && <Alert severity="error" sx={{ mt: 2 }}>{apiErrorMessage(save.error, "The manual results could not be saved.")}</Alert>}
      </DialogContent>
      <DialogActions>
        {missingNote && <Typography variant="caption" color="text.secondary" sx={{ mr: "auto", pl: 1 }}>Add a note to each failed or blocked case.</Typography>}
        <Button onClick={onClose} disabled={save.isPending}>Cancel</Button>
        <Button variant="contained" onClick={() => save.mutate()} disabled={!results.length || missingNote || save.isPending}>
          {save.isPending ? "Saving…" : `Save ${results.length} result${results.length === 1 ? "" : "s"}`}
        </Button>
      </DialogActions>
    </Dialog>
  );
}
