import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import AddIcon from "@mui/icons-material/Add";
import EditOutlinedIcon from "@mui/icons-material/EditOutlined";
import { useAuth } from "@/contexts/AuthContext";
import { useCreateProject, useUpdateProject } from "@/hooks/useProjects";
import { useSelectedProject } from "@/hooks/useSelectedProject";
import { apiErrorMessage } from "@/services/apiError";

export const PROJECT_CREATE_EVENT = "qtxpert:open-project-create";

export default function ProjectSelector({ topLevel = false }: { topLevel?: boolean }) {
  const { user } = useAuth();
  const { projects, projectsLoaded, projectsFailed, selectedProjectId, selectedProject, selectProject } = useSelectedProject();
  const createProject = useCreateProject();
  const updateProject = useUpdateProject();
  const theme = useTheme();
  const compactViewport = useMediaQuery(theme.breakpoints.down("md"));
  const [createOpen, setCreateOpen] = useState(false);
  const [editOpen, setEditOpen] = useState(false);
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const [editName, setEditName] = useState("");
  const [editDescription, setEditDescription] = useState("");
  const isAdmin = user?.role === "admin";
  const canCreate = user?.role !== "viewer";

  useEffect(() => {
    if (!selectedProject) return;
    setEditName(selectedProject.name);
    setEditDescription(selectedProject.description ?? "");
  }, [selectedProject]);

  useEffect(() => {
    const openCreateDialog = () => setCreateOpen(true);
    window.addEventListener(PROJECT_CREATE_EVENT, openCreateDialog);
    return () => window.removeEventListener(PROJECT_CREATE_EVENT, openCreateDialog);
  }, []);

  if (!topLevel) return null;

  const handleCreate = async () => {
    if (!name.trim()) return;
    const project = await createProject.mutateAsync({ name: name.trim(), description }).catch(() => null);
    if (project) selectProject(project.id);
  };

  const handleUpdate = async () => {
    if (!selectedProject || !editName.trim()) return;
    const updated = await updateProject.mutateAsync({
      id: selectedProject.id,
      name: editName.trim(),
      description: editDescription,
    }).catch(() => null);
    if (updated) setEditOpen(false);
  };

  const createDialog = (
    <ProjectDialog
      open={createOpen}
      title="New project"
      confirmLabel="Create"
      busyLabel="Creating…"
      name={name}
      description={description}
      busy={createProject.isPending}
      error={createProject.isError ? apiErrorMessage(createProject.error, "The project could not be created.") : ""}
      onNameChange={setName}
      onDescriptionChange={setDescription}
      onClose={() => setCreateOpen(false)}
      onConfirm={handleCreate}
    />
  );

  const editDialog = selectedProject && isAdmin ? (
    <ProjectDialog
      open={editOpen}
      title="Edit project"
      confirmLabel="Save"
      busyLabel="Saving…"
      name={editName}
      description={editDescription}
      busy={updateProject.isPending}
      error={updateProject.isError ? apiErrorMessage(updateProject.error, "The project could not be saved.") : ""}
      onNameChange={setEditName}
      onDescriptionChange={setEditDescription}
      onClose={() => setEditOpen(false)}
      onConfirm={handleUpdate}
    />
  ) : null;

  if (projects.length === 0 && !projectsLoaded) {
    return (
      <Typography color="text.secondary" role="status">
        {projectsFailed ? "Projects could not be loaded. Reload the page to try again." : "Loading projects…"}
      </Typography>
    );
  }

  if (projects.length === 0) {
    return (
      <Stack direction="row" spacing={2} alignItems="center">
        <Typography color="text.secondary">No projects yet.</Typography>
        {canCreate && <Button startIcon={<AddIcon />} variant="outlined" onClick={() => setCreateOpen(true)}>
          Create project
        </Button>}
        {createDialog}
      </Stack>
    );
  }

  return (
    <Stack direction="row" spacing={1} alignItems="center" sx={{ width: "100%", minWidth: 0 }}>
      <TextField
        select
        size="small"
        label="Project"
        value={selectedProjectId}
        onChange={(event) => selectProject(event.target.value)}
        sx={{ minWidth: 0, flex: "1 1 0" }}
      >
        {projects.map((project) => (
          <MenuItem key={project.id} value={project.id}>
            {project.name}
          </MenuItem>
        ))}
      </TextField>
      {isAdmin && selectedProject && (
        <Tooltip title="Edit project name">
          <IconButton size="small" onClick={() => setEditOpen(true)} aria-label="Edit project">
            <EditOutlinedIcon fontSize="small" />
          </IconButton>
        </Tooltip>
      )}
      {canCreate && <Tooltip title="New project">
        <Button
          size="small"
          startIcon={<AddIcon />}
          onClick={() => setCreateOpen(true)}
          aria-label="Create new project"
          sx={{ flexShrink: 0, minWidth: compactViewport ? 32 : undefined, px: compactViewport ? 0.5 : undefined, "& .MuiButton-startIcon": { mr: compactViewport ? 0 : undefined, ml: compactViewport ? 0 : undefined } }}
        >
          {compactViewport ? "" : "New project"}
        </Button>
      </Tooltip>}
      {createDialog}
      {editDialog}
    </Stack>
  );
}

function ProjectDialog({
  open,
  title,
  confirmLabel,
  busyLabel,
  name,
  description,
  busy,
  error,
  onNameChange,
  onDescriptionChange,
  onClose,
  onConfirm,
}: {
  open: boolean;
  title: string;
  confirmLabel: string;
  busyLabel: string;
  name: string;
  description: string;
  busy: boolean;
  error: string;
  onNameChange: (value: string) => void;
  onDescriptionChange: (value: string) => void;
  onClose: () => void;
  onConfirm: () => void;
}) {
  return (
    <Dialog open={open} onClose={onClose} maxWidth="xs" fullWidth>
      <DialogTitle>{title}</DialogTitle>
      <DialogContent>
        <Box sx={{ display: "flex", flexDirection: "column", gap: 2, pt: 1 }}>
          <TextField label="Project name" value={name} onChange={(event) => onNameChange(event.target.value)} autoFocus fullWidth />
          <TextField label="Description (optional)" value={description} onChange={(event) => onDescriptionChange(event.target.value)} multiline minRows={2} fullWidth />
          {error && <Alert severity="error">{error}</Alert>}
        </Box>
      </DialogContent>
      <DialogActions>
        <Button onClick={onClose}>Cancel</Button>
        <Button variant="contained" onClick={onConfirm} disabled={!name.trim() || busy}>
          {busy ? busyLabel : confirmLabel}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

