import { Alert, Button } from "@mui/material";

/** Shown in place of a list that could not be loaded, so that it does not look empty. */
export default function LoadFailedAlert({ what, onRetry }: { what: string; onRetry: () => unknown }) {
  return (
    <Alert severity="error" action={<Button color="inherit" size="small" onClick={() => void onRetry()}>Try again</Button>}>
      {what} could not be loaded.
    </Alert>
  );
}
