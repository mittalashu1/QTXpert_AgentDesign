import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert, Box, Button, Card, CardContent, CircularProgress, Dialog, DialogActions, DialogContent, DialogTitle,
  Link, Stack, TextField, Typography,
} from "@mui/material";
import CheckCircleRoundedIcon from "@mui/icons-material/CheckCircleRounded";
import RadioButtonUncheckedIcon from "@mui/icons-material/RadioButtonUnchecked";
import { useLaptops } from "@/hooks/useLaptops";
import { localRunnersApi } from "@/services/api";
import { API_BASE_URL } from "@/services/apiClient";
import { apiErrorMessage } from "@/services/apiError";

const SETUP_FILE = "Connect-QTXpert.cmd";
const isWindows = () => /Windows/i.test(navigator.userAgent);

/** A file that installs the runner on this laptop and connects it, without a command to copy. */
function downloadSetupFile(code: string) {
  const site = window.location.origin;
  const api = new URL(API_BASE_URL, site).href.replace(/\/$/, "");
  const script = [
    "@echo off",
    "title Connect this laptop to QTXpert",
    `set "QTXPERT_CODE=${code}"`,
    "powershell -NoProfile -ExecutionPolicy Bypass -Command \"$ErrorActionPreference='Stop'; $ProgressPreference='SilentlyContinue'; "
      + "[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072; "
      + "$f = Join-Path $env:TEMP 'qtxpert-connect.ps1'; "
      + `Invoke-WebRequest -UseBasicParsing '${site}/laptop/connect.ps1' -OutFile $f; & $f -SiteUrl '${site}' -ApiUrl '${api}'"`,
    "pause",
    "",
  ].join("\r\n");
  const url = URL.createObjectURL(new Blob([script], { type: "application/octet-stream" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = SETUP_FILE;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

function Step({ done, active, title, children }: { done: boolean; active: boolean; title: string; children?: React.ReactNode }) {
  return <Stack component="li" direction="row" spacing={1.25} alignItems="flex-start">
    <Box sx={{ width: 22, flexShrink: 0, pt: .2, lineHeight: 0 }}>
      {done ? <CheckCircleRoundedIcon color="success" fontSize="small" titleAccess="Done" />
        : active ? <CircularProgress size={18} aria-label="Waiting" />
          : <RadioButtonUncheckedIcon color="disabled" fontSize="small" titleAccess="Not started" />}
    </Box>
    <Box>
      <Typography variant="body2" fontWeight={700}>{title}</Typography>
      {!done && <Typography component="div" variant="body2" color="text.secondary">{children}</Typography>}
    </Box>
  </Stack>;
}

/** Shows whether the user's laptop and phone are ready, and connects or disconnects a laptop. */
export default function LaptopConnection() {
  const queryClient = useQueryClient();
  const { query, laptops, online, ready, devices } = useLaptops();
  const [connecting, setConnecting] = useState(false);
  const [managing, setManaging] = useState(false);
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["laptops"] });
  const setup = useMutation({
    mutationFn: () => localRunnersApi.createEnrollment().then((response) => response.data),
    gcTime: 0,
    onSuccess: (enrollment) => downloadSetupFile(enrollment.enrollment_token),
  });
  const disconnect = useMutation({
    mutationFn: (laptopId: string) => localRunnersApi.revoke(laptopId),
    onSettled: refresh,
  });
  const [renaming, setRenaming] = useState<{ id: string; name: string } | null>(null);
  const rename = useMutation({
    mutationFn: (laptop: { id: string; name: string }) => localRunnersApi.rename(laptop.id, laptop.name.trim()),
    onSuccess: async () => { await refresh(); setRenaming(null); },
  });
  const closeManage = () => { setManaging(false); setRenaming(null); rename.reset(); disconnect.reset(); };
  // The setup window runs next to this page, so follow it closely while it is open.
  useQuery({
    queryKey: ["laptops-follow"],
    queryFn: () => refresh().then(() => Date.now()),
    enabled: connecting,
    refetchInterval: 4000,
  });

  const openConnect = () => {
    setConnecting(true);
    if (isWindows()) setup.mutate();
  };
  const closeConnect = () => { setConnecting(false); setup.reset(); };

  const added = laptops.find((laptop) => laptop.id === setup.data?.runner_id);
  const addedReady = Boolean(added && ready.includes(added));
  const addedPhone = addedReady && Boolean(added?.devices.length);

  const names = [...new Set((ready.length ? ready : online).map((laptop) => laptop.name))].join(", ");
  const lastSeen = laptops.flatMap((laptop) => laptop.last_seen_at ? [laptop.last_seen_at] : []).sort().at(-1);
  const status = query.isPending ? "Checking your laptop…"
    : query.isError && !query.data ? "Could not check your laptop."
      : devices.length ? `${devices.length} Android device${devices.length === 1 ? "" : "s"} ready on ${names}.`
        : ready.length ? `${names} is connected. Plug in the phone, unlock it and allow USB debugging.`
          : online.length ? `${names} is connected and still being set up.`
            : laptops.length ? `Your laptop is offline${lastSeen ? ` since ${new Date(lastSeen).toLocaleString()}` : ""}. Turn it on and sign in to Windows.`
              : "Connect the laptop that your Android phone is plugged into. You do this once, for all your projects.";

  return <Card variant="outlined">
    <CardContent sx={{ "&:last-child": { pb: 2 } }}>
      <Stack direction={{ xs: "column", sm: "row" }} justifyContent="space-between" spacing={1.5} alignItems={{ sm: "center" }}>
        <Box>
          <Typography variant="subtitle2" fontWeight={800}>Local phone</Typography>
          <Typography variant="body2" color="text.secondary" role="status">{status}</Typography>
        </Box>
        <Stack direction="row" spacing={1} sx={{ flexShrink: 0 }}>
          {query.isError && <Button size="small" onClick={() => void query.refetch()}>Retry</Button>}
          {laptops.length > 0 && <Button size="small" onClick={() => setManaging(true)}>Laptops</Button>}
          <Button size="small" variant={query.isSuccess && !laptops.length ? "contained" : "outlined"} onClick={openConnect}>
            {laptops.length ? "Connect another laptop" : "Connect local phone"}
          </Button>
        </Stack>
      </Stack>
    </CardContent>

    <Dialog open={connecting} onClose={closeConnect} fullWidth maxWidth="sm">
      <DialogTitle>{addedPhone ? "Your phone is ready" : "Connect local phone"}</DialogTitle>
      <DialogContent>
        {!isWindows() ? <Alert severity="info">
          Open QTXpert on the Windows laptop that the phone is plugged into, and press this button there.
        </Alert> : setup.isError ? <Alert severity="error">{apiErrorMessage(setup.error, "The setup file could not be created. Try again.")}</Alert>
          : <Stack component="ol" spacing={2} sx={{ listStyle: "none", p: 0, m: 0 }}>
            <Step done={Boolean(added)} active title={`Open ${SETUP_FILE} from your downloads`}>
              If the browser or Windows warns you, choose <b>Keep</b>, then <b>More info</b> and <b>Run anyway</b>. The file
              connects this laptop to your account, so do not share it. It works once, for 20 minutes.{" "}
              {setup.data && <Link component="button" type="button" variant="body2" onClick={() => setup.mutate()}>Download again</Link>}
            </Step>
            <Step done={addedReady} active={Boolean(added)} title="QTXpert sets up the laptop">
              This can take several minutes the first time. It downloads the Android tools if they are missing, under
              the <Link href="https://developer.android.com/studio/terms" target="_blank" rel="noreferrer">Android SDK terms</Link>.
            </Step>
            <Step done={addedPhone} active={addedReady} title="Plug in the phone and allow USB debugging">
              On the phone, open Settings, About phone, and tap Build number seven times. Then turn on USB debugging in
              Developer options, plug in the cable, and tap <b>Allow</b>.
            </Step>
          </Stack>}
        {addedPhone && <Alert severity="success" sx={{ mt: 2 }}>
          This laptop now works in all your projects, and reconnects when you sign in to Windows.
        </Alert>}
      </DialogContent>
      <DialogActions>
        {setup.isError && <Button onClick={() => setup.mutate()}>Try again</Button>}
        <Button onClick={closeConnect}>{addedPhone ? "Done" : "Close"}</Button>
      </DialogActions>
    </Dialog>

    <Dialog open={managing} onClose={closeManage} fullWidth maxWidth="sm">
      <DialogTitle>Connected laptops</DialogTitle>
      <DialogContent>
        <Stack spacing={1.5}>
          <Typography variant="body2" color="text.secondary">Each laptop works in all your projects. Only you can use it.</Typography>
          {laptops.map((laptop) => renaming?.id === laptop.id ? <Stack key={laptop.id} component="form" direction="row" spacing={1}
            alignItems="center" onSubmit={(event) => { event.preventDefault(); rename.mutate(renaming); }}>
            <TextField autoFocus fullWidth size="small" label="Laptop name" value={renaming.name} slotProps={{ htmlInput: { maxLength: 120 } }}
              onChange={(event) => setRenaming({ id: laptop.id, name: event.target.value })} />
            <Button type="submit" size="small" variant="contained" disabled={!renaming.name.trim() || rename.isPending}>Save</Button>
            <Button size="small" onClick={() => { setRenaming(null); rename.reset(); }}>Cancel</Button>
          </Stack> : <Stack key={laptop.id} direction="row" justifyContent="space-between" alignItems="center" spacing={1}>
            <Box>
              <Typography variant="body2" fontWeight={700}>{laptop.name}</Typography>
              <Typography variant="caption" color="text.secondary">
                {laptop.status === "online" ? "Online" : "Offline"} · connected {new Date(laptop.created_at).toLocaleString()}
              </Typography>
            </Box>
            <Stack direction="row" sx={{ flexShrink: 0 }}>
              <Button size="small" aria-label={`Rename ${laptop.name}`}
                onClick={() => { rename.reset(); setRenaming({ id: laptop.id, name: laptop.name }); }}>Rename</Button>
              <Button size="small" color="error" disabled={disconnect.isPending} aria-label={`Disconnect ${laptop.name}`}
                onClick={() => disconnect.mutate(laptop.id)}>Disconnect</Button>
            </Stack>
          </Stack>)}
          {!laptops.length && <Typography variant="body2">No laptop is connected.</Typography>}
          {rename.isError && <Alert severity="error">{apiErrorMessage(rename.error, "The laptop could not be renamed.")}</Alert>}
          {disconnect.isError && <Alert severity="error">{apiErrorMessage(disconnect.error, "The laptop could not be disconnected.")}</Alert>}
        </Stack>
      </DialogContent>
      <DialogActions><Button onClick={closeManage}>Close</Button></DialogActions>
    </Dialog>
  </Card>;
}
