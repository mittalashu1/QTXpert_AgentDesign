import { useEffect, useRef, useState } from "react";
import { Link as RouterLink } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, Card, CardContent, Chip, FormControlLabel, MenuItem, Select, Stack, Switch, Typography } from "@mui/material";
import DefectIssue from "@/components/DefectIssue";
import LoadFailedAlert from "@/components/LoadFailedAlert";
import { defectsApi } from "@/services/api";
import { apiErrorMessage } from "@/services/apiError";
import { isDefectOpen } from "@/utils/defects";
import type { DefectStatus, ProjectDefect } from "@/types/domain";

const STATUSES: Array<[DefectStatus, string]> = [["open", "Open"], ["in_progress", "In progress"], ["resolved", "Resolved"], ["closed", "Closed"]];

/** The cases where the defect was found. */
function foundAt(defect: ProjectDefect) {
  if (defect.job_id) return `/autopilot?${new URLSearchParams({ job: defect.job_id, outcome: "failed" })}`;
  return defect.execution_run_id ? `/reports?${new URLSearchParams({ run: defect.execution_run_id, outcome: "failed" })}` : null;
}

/** Every defect of the project. The Dashboard counts the open ones. */
export default function ProjectDefects({ projectId, focus }: { projectId: string; focus: boolean }) {
  const queryClient = useQueryClient();
  const card = useRef<HTMLDivElement>(null);
  const [showAll, setShowAll] = useState(false);
  const defects = useQuery({
    queryKey: ["defects", projectId],
    queryFn: async () => (await defectsApi.list(projectId)).data,
  });
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: ["defects", projectId] });
    void queryClient.invalidateQueries({ queryKey: ["dashboard", projectId] });
  };
  const update = useMutation({
    mutationFn: ({ id, status }: { id: string; status: DefectStatus }) => defectsApi.setStatus(id, status),
    onSuccess: refresh,
  });
  const loaded = Boolean(defects.data);
  useEffect(() => {
    if (focus && loaded) card.current?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, [focus, loaded]);

  const open = defects.data?.filter(isDefectOpen) ?? [];
  const shown = showAll ? defects.data ?? [] : open;

  return <Card ref={card} variant="outlined" sx={{ mb: 2.5, scrollMarginTop: 80 }}>
    <CardContent sx={{ p: 1.75, "&:last-child": { pb: 1.75 } }}>
      <Stack direction="row" spacing={1} justifyContent="space-between" alignItems="center">
        <Stack direction="row" spacing={1} alignItems="center">
          <Typography variant="h6" fontWeight={800}>Defects</Typography>
          {defects.data && <Chip size="small" variant="outlined" label={`${open.length} open`} />}
        </Stack>
        {Boolean(defects.data && defects.data.length > open.length) && <FormControlLabel sx={{ mr: 0 }}
          control={<Switch size="small" checked={showAll} onChange={(event) => setShowAll(event.target.checked)} />} label="Show closed" />}
      </Stack>
      {defects.isError && !defects.data && <LoadFailedAlert what="Defects" onRetry={defects.refetch} />}
      {update.isError && <Alert severity="error" sx={{ mt: 1 }}>{apiErrorMessage(update.error, "The status could not be saved.")}</Alert>}
      {defects.data && !shown.length && <Typography variant="body2" color="text.secondary" sx={{ mt: 0.5 }}>
        No open defects. Log one from a failed case in a run.
      </Typography>}
      <Stack spacing={1} sx={{ mt: shown.length ? 1.25 : 0 }}>
        {shown.map((defect) => {
          const path = foundAt(defect);
          return <Stack key={defect.id} direction={{ xs: "column", md: "row" }} spacing={1} alignItems={{ md: "center" }}
            sx={{ p: 1.1, border: "1px solid", borderColor: "divider", borderRadius: 1 }}>
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography variant="body2" fontWeight={700} sx={{ overflowWrap: "anywhere" }}>{defect.title}</Typography>
              <Typography variant="caption" color="text.secondary">
                {defect.severity}{defect.created_at ? ` · ${new Date(defect.created_at).toLocaleDateString()}` : ""}
              </Typography>
            </Box>
            <Stack direction="row" spacing={1} alignItems="center" flexWrap="wrap" useFlexGap>
              <DefectIssue defect={defect} onSent={refresh} />
              {path && <Button size="small" component={RouterLink} to={path}>Open failed cases</Button>}
              <Select size="small" value={defect.status} disabled={update.isPending}
                inputProps={{ "aria-label": `Status of ${defect.defect_key}` }}
                onChange={(event) => update.mutate({ id: defect.id, status: event.target.value as DefectStatus })}>
                {STATUSES.map(([value, label]) => <MenuItem key={value} value={value}>{label}</MenuItem>)}
              </Select>
            </Stack>
          </Stack>;
        })}
      </Stack>
    </CardContent>
  </Card>;
}
