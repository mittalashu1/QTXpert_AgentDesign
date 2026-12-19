import { useId, useState, type ReactNode } from "react";
import { IconButton, Popover, Typography } from "@mui/material";
import InfoOutlinedIcon from "@mui/icons-material/InfoOutlined";

export function FieldHint({ label, children }: { label: string; children: ReactNode }) {
  const id = useId();
  const [anchor, setAnchor] = useState<HTMLButtonElement | null>(null);
  return <>
    <IconButton size="small" aria-label={label} aria-expanded={Boolean(anchor)}
      aria-controls={anchor ? id : undefined} onClick={(event) => setAnchor(event.currentTarget)}>
      <InfoOutlinedIcon fontSize="inherit" />
    </IconButton>
    <Popover id={id} open={Boolean(anchor)} anchorEl={anchor} onClose={() => setAnchor(null)}
      anchorOrigin={{ vertical: "bottom", horizontal: "left" }}>
      <Typography component="div" variant="body2" sx={{ p: 1.5, maxWidth: 300 }}>{children}</Typography>
    </Popover>
  </>;
}
