import { useState } from "react";
import { Button, Stack, TextField } from "@mui/material";

const PRIVATE_KEY = /pass|pin|otp|secret|token/i;

type Props = {
  inputKey: string;
  disabled: boolean;
  onSave: (value: string) => Promise<unknown>;
};

/** Adds one Test Data value for this target. The value is write-only. */
export default function NewFixtureValue({ inputKey, disabled, onSave }: Props) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const name = inputKey.replaceAll("_", " ");

  if (!open) {
    return <Button size="small" disabled={disabled} onClick={() => setOpen(true)} sx={{ whiteSpace: "nowrap" }} aria-label={`Enter a new value for ${name}`}>
      Enter new value
    </Button>;
  }
  const save = () => onSave(value).then(() => { setValue(""); setOpen(false); }, () => undefined);
  return <Stack direction="row" spacing={1} alignItems="center">
    <TextField
      size="small"
      label={`New value for ${name}`}
      type={PRIVATE_KEY.test(inputKey) ? "password" : "text"}
      autoComplete="off"
      value={value}
      onChange={(event) => setValue(event.target.value)}
    />
    <Button size="small" variant="outlined" disabled={disabled || !value.trim()} onClick={() => void save()}>Save</Button>
    <Button size="small" onClick={() => { setValue(""); setOpen(false); }}>Cancel</Button>
  </Stack>;
}
