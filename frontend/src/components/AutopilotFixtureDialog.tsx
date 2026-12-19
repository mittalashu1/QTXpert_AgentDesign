import { useState } from "react";
import { FieldHint } from "@/components/FieldHint";
import {
  Alert, Button, Dialog, DialogActions, DialogContent, DialogTitle, Stack, TextField, Typography,
} from "@mui/material";

interface FixtureRequest {
  key: string;
  label: string;
  question?: string | null;
  required_for: string[];
}

interface Props {
  requests: FixtureRequest[];
  onClose: () => void;
  onDownload: () => Promise<void>;
  onImport: (file: File) => Promise<void>;
  onSave: (entries: { key: string; value: string }[]) => Promise<void>;
  errorMessage: (error: unknown, fallback: string) => string;
}

export default function AutopilotFixtureDialog({
  requests, onClose, onDownload, onImport, onSave, errorMessage,
}: Props) {
  const [values, setValues] = useState<Record<string, string>>({});
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const entries = requests.flatMap(({ key }) => values[key]?.trim() ? [{ key, value: values[key].trim() }] : []);
  const caseCount = new Set(requests.flatMap((request) => request.required_for)).size;
  const perform = async (action: () => Promise<void>, close = false) => {
    setBusy(true);
    setError("");
    try {
      await action();
      if (close) onClose();
    } catch (err) {
      setError(errorMessage(err, "Test Data could not be updated."));
    } finally {
      setBusy(false);
    }
  };

  return <Dialog open onClose={busy ? undefined : onClose} fullWidth maxWidth="sm">
    <DialogTitle>Required Test Data</DialogTitle>
    <DialogContent dividers>
      <Stack spacing={2}>
        <Stack direction="row" spacing={.5} alignItems="center">
          <Typography variant="body2">{requests.length} shared inputs{caseCount > 0 ? ` for ${caseCount} cases` : ""}</Typography>
          <FieldHint label="Help with required Test Data">Enter known values here or import the Excel template. Saved values can be reused for this target.</FieldHint>
        </Stack>
        <Stack direction="row" spacing={1} flexWrap="wrap" useFlexGap>
          <Button size="small" disabled={busy} onClick={() => void perform(onDownload)}>Download Excel</Button>
          <Button size="small" component="label" disabled={busy}>
            Import and save Excel
            <input hidden type="file" accept=".xlsx" onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              event.currentTarget.value = "";
              if (file) void perform(() => onImport(file), true);
            }} />
          </Button>
        </Stack>
        {error && <Alert severity="error">{error}</Alert>}
        {requests.map((request) => <TextField key={request.key} fullWidth size="small"
          label={request.label} value={values[request.key] ?? ""} disabled={busy}
          onChange={(event) => setValues((current) => ({ ...current, [request.key]: event.target.value }))}
          helperText={[request.question, request.required_for.length > 0 ? `${request.required_for.length} affected cases` : ""].filter(Boolean).join(" · ")}
          slotProps={{ htmlInput: { maxLength: 4000 } }} />)}
      </Stack>
    </DialogContent>
    <DialogActions>
      <Button disabled={busy} onClick={onClose}>Close</Button>
      <Button variant="contained" disabled={busy || entries.length === 0} onClick={() => void perform(() => onSave(entries), true)}>
        {busy ? "Working…" : "Save Test Data"}
      </Button>
    </DialogActions>
  </Dialog>;
}
