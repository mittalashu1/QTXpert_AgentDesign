import { Stack, Typography } from "@mui/material";
import type { ReactNode } from "react";
import { FieldHint } from "@/components/FieldHint";

export default function PageHeader({ title, description, actions }: {
  title: string;
  description?: string;
  actions?: ReactNode;
}) {
  return (
    <Stack component="header" direction={{ xs: "column", sm: "row" }} spacing={1}
      alignItems={{ sm: "center" }} justifyContent="space-between" sx={{ py: .75, mb: 1.5 }}>
      <Stack direction="row" spacing={.5} alignItems="center">
        <Typography component="h1" variant="h4" fontWeight={750}>{title}</Typography>
        {description && <FieldHint label={"About " + title}>{description}</FieldHint>}
      </Stack>
      {actions}
    </Stack>
  );
}
