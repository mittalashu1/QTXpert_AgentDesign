import { useEffect, useState } from "react";
import { Alert, Box, Button, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle } from "@mui/material";
import { uploadsApi } from "@/services/api";

export interface VisualEvidence {
  asset_id: string;
  kind: "screenshot" | "video";
  filename?: string;
}

export function RunEvidencePreview({ asset, onClose }: { asset: VisualEvidence; onClose: () => void }) {
  const [url, setUrl] = useState("");
  const [failed, setFailed] = useState(false);
  const label = asset.kind === "video" ? "Video" : "Screenshot";

  useEffect(() => {
    let active = true;
    let previewUrl = "";
    void uploadsApi.download(asset.asset_id).then(({ data }) => {
      if (!active) return;
      previewUrl = URL.createObjectURL(data);
      setUrl(previewUrl);
    }).catch(() => { if (active) setFailed(true); });
    return () => {
      active = false;
      if (previewUrl) URL.revokeObjectURL(previewUrl);
    };
  }, [asset.asset_id]);

  return (
    <Dialog open onClose={onClose} maxWidth="md" fullWidth aria-labelledby="run-evidence-title">
      <DialogTitle id="run-evidence-title">{label}</DialogTitle>
      <DialogContent dividers sx={{ display: "grid", placeItems: "center", minHeight: 120 }}>
        {failed ? <Alert severity="warning">This {label.toLowerCase()} could not be previewed.</Alert>
          : !url ? <CircularProgress size={24} aria-label={`Loading ${label.toLowerCase()}`} />
            : asset.kind === "video"
              ? <Box component="video" controls src={url} onError={() => setFailed(true)} aria-label="Test recording" sx={{ maxWidth: "100%", maxHeight: "65vh" }} />
              : <Box component="img" src={url} onError={() => setFailed(true)} alt="Captured screen from the test case" sx={{ maxWidth: "100%", maxHeight: "65vh", objectFit: "contain" }} />}
      </DialogContent>
      <DialogActions>
        {url && <Button component="a" href={url} download={asset.filename || (asset.kind === "video" ? "test-video.mp4" : "test-screenshot.png")}>Download</Button>}
        <Button onClick={onClose}>Close</Button>
      </DialogActions>
    </Dialog>
  );
}
