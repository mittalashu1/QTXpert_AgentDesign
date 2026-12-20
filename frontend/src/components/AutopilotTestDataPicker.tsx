import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Alert, Button, Checkbox, Dialog, DialogActions, DialogContent, DialogTitle,
  FormControlLabel, Stack, Typography,
} from "@mui/material";
import { useRepositoryAssets, repositoryAssetBytes } from "@/components/repositoryAssets";
import { isReusableProjectDocument } from "@/types/domain";
import { apiClient } from "@/services/apiClient";

export interface TestDataSelection {
  record_ids: string[];
  file_ids: string[];
}

export const EMPTY_TEST_DATA_SELECTION: TestDataSelection = { record_ids: [], file_ids: [] };

type SavedInput = { id: string; label: string; category: "credential" | "test_data"; application: string; updated_at: string };
const TEST_DATA_EXTENSIONS = ["csv", "xlsx"];

export default function AutopilotTestDataPicker({ projectId, selection, onApply, onClose }: {
  projectId: string;
  selection: TestDataSelection;
  onApply: (selection: TestDataSelection) => void;
  onClose: () => void;
}) {
  const [draft, setDraft] = useState(selection);
  const params = new URLSearchParams({ project_id: projectId });
  selection.record_ids.forEach((id) => params.append("selected_id", id));
  const savedInputs = useQuery({
    queryKey: ["autopilot-saved-inputs", projectId, selection.record_ids],
    queryFn: async () => (await apiClient.get<SavedInput[]>("/autopilot/test-data", { params })).data,
  });
  const files = useRepositoryAssets({ projectId, extensions: TEST_DATA_EXTENSIONS });
  const testDataFiles = files.assets.filter((asset) => !isReusableProjectDocument(asset));
  const unavailableRecords = savedInputs.isSuccess ? draft.record_ids.filter((id) => !savedInputs.data.some((item) => item.id === id)) : [];
  const unavailableFiles = files.isSuccess ? draft.file_ids.filter((id) => !testDataFiles.some((item) => item.id === id)) : [];
  const toggle = (key: keyof TestDataSelection, id: string) => setDraft((current) => ({
    ...current,
    [key]: current[key].includes(id) ? current[key].filter((item) => item !== id) : [...current[key], id],
  }));

  return <Dialog open onClose={onClose} fullWidth maxWidth="sm">
    <DialogTitle>Select Test Data</DialogTitle>
    <DialogContent dividers>
      <Stack spacing={1.5}>
        <Typography variant="subtitle2">Saved values</Typography>
        {savedInputs.isLoading ? <Typography variant="body2">Loading saved values…</Typography>
          : savedInputs.isError ? <Alert severity="error" action={<Button onClick={() => void savedInputs.refetch()}>Retry</Button>}>Saved values could not be loaded.</Alert>
          : savedInputs.data?.length ? <Stack>{savedInputs.data.map((item) => <FormControlLabel key={item.id}
            control={<Checkbox checked={draft.record_ids.includes(item.id)}
              disabled={draft.record_ids.length >= 50 && !draft.record_ids.includes(item.id)}
              onChange={() => toggle("record_ids", item.id)} />}
            label={<><Typography variant="body2">{item.label}</Typography><Typography variant="caption" color="text.secondary">
              {item.application} · {new Date(item.updated_at).toLocaleString()}
            </Typography></>} />)}</Stack>
          : <Typography variant="body2" color="text.secondary">No saved values for this project.</Typography>}
        <Typography variant="subtitle2">Test Data files</Typography>
        {files.isLoading ? <Typography variant="body2">Loading files…</Typography>
          : files.isError ? <Alert severity="error" action={<Button onClick={() => void files.refetch()}>Retry</Button>}>Test Data files could not be loaded.</Alert>
          : testDataFiles.length ? <Stack>{testDataFiles.map((asset) => <FormControlLabel key={asset.id}
            control={<Checkbox checked={draft.file_ids.includes(asset.id)}
              disabled={asset.size_bytes > 512 * 1024 || (draft.file_ids.length >= 10 && !draft.file_ids.includes(asset.id))}
              onChange={() => toggle("file_ids", asset.id)} />}
            label={<><Typography variant="body2">{asset.filename}</Typography><Typography variant="caption" color="text.secondary">{repositoryAssetBytes(asset.size_bytes)}</Typography></>} />)}</Stack>
          : <Typography variant="body2" color="text.secondary">No CSV or Excel Test Data files in this project.</Typography>}
        <Typography variant="caption" color="text.secondary">Files can use Field and Value columns or the Required Test Data worksheet. Select saved sign-in values above.</Typography>
        {unavailableRecords.length + unavailableFiles.length > 0 && <Alert severity="info" action={<Button onClick={() => setDraft((current) => ({
          record_ids: current.record_ids.filter((id) => !unavailableRecords.includes(id)),
          file_ids: current.file_ids.filter((id) => !unavailableFiles.includes(id)),
        }))}>Remove unavailable</Button>}>Some selections are no longer in this project.</Alert>}
      </Stack>
    </DialogContent>
    <DialogActions>
      <Button onClick={() => setDraft(EMPTY_TEST_DATA_SELECTION)} disabled={!draft.record_ids.length && !draft.file_ids.length}>Clear selection</Button>
      <Button onClick={onClose}>Cancel</Button>
      <Button onClick={() => onApply(draft)} variant="contained">Use selected</Button>
    </DialogActions>
  </Dialog>;
}
