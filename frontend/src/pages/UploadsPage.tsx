import { ChangeEvent, useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  FormControl,
  InputLabel,
  LinearProgress,
  MenuItem,
  Select,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import CloudUploadOutlinedIcon from "@mui/icons-material/CloudUploadOutlined";
import DownloadOutlinedIcon from "@mui/icons-material/DownloadOutlined";
import DeleteOutlineOutlinedIcon from "@mui/icons-material/DeleteOutlineOutlined";
import FolderOutlinedIcon from "@mui/icons-material/FolderOutlined";
import { uploadsApi } from "@/services/api";
import { apiClient } from "@/services/apiClient";
import { isReusableProjectDocument, UploadedAsset } from "@/types/domain";
import { repositoryAssetExtension } from "@/components/repositoryAssets";
import { useSelectedProject } from "@/hooks/useSelectedProject";
import PageHeader from "@/components/PageHeader";

type UploadKind = "test_data" | "document";

type SavedAutopilotInput = {
  id: string;
  label: string;
  category: "credential" | "test_data";
  application: string;
  updated_at: string;
};

const DOCUMENT_EXTENSIONS = new Set([
  "pdf", "docx", "pptx", "txt", "md", "json", "csv", "xlsx", "xls", "xml", "yaml", "yml", "html", "htm",
]);
const TEST_DATA_EXTENSIONS = new Set(["csv", "json", "xlsx", "xls", "xml", "yaml", "yml", "txt"]);
const MOBILE_EXTENSIONS = new Set(["apk", "ipa"]);
const DOCUMENT_ACCEPT = ".pdf,.docx,.pptx,.txt,.md,.json,.csv,.xlsx,.xls,.xml,.yaml,.yml,.html,.htm,.apk,.ipa";
const TEST_DATA_ACCEPT = ".csv,.json,.xlsx,.xls,.xml,.yaml,.yml,.txt";
const DOCUMENT_MAX_UPLOAD_MB = 25;
const MOBILE_PACKAGE_MAX_UPLOAD_MB = 300;

function formatBytes(value: number) {
  if (value < 1024) return `${value} B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)} KB`;
  if (value < 1024 * 1024 * 1024) return `${(value / 1024 / 1024).toFixed(1)} MB`;
  return `${(value / 1024 / 1024 / 1024).toFixed(2)} GB`;
}

function categoryLabel(category: string) {
  return category.replaceAll("_", " ").replace(/\b\w/g, (match) => match.toUpperCase());
}

function isExecutionEvidence(asset: UploadedAsset) {
  const category = String(asset.category || "").trim().toLowerCase();
  const source = String(asset.source_module || "").trim().toLowerCase();
  return ["autopilot_evidence", "execution_evidence"].includes(category)
    || ["autopilot_evidence", "execution_report"].includes(source);
}

function isMobileBuild(asset: UploadedAsset) {
  const category = String(asset.category || "").trim().toLowerCase();
  return MOBILE_EXTENSIONS.has(category) || MOBILE_EXTENSIONS.has(repositoryAssetExtension(asset));
}

function isDocumentRepositoryAsset(asset: UploadedAsset) {
  const source = String(asset.source_module || "").trim().toLowerCase();
  if (isExecutionEvidence(asset) || source === "test_data") return false;
  // isReusableProjectDocument intentionally recognizes legacy categories by
  // extension/source, so documents remain visible after the repository split.
  return isReusableProjectDocument(asset) || isMobileBuild(asset);
}

function isTestData(asset: UploadedAsset) {
  const category = String(asset.category || "").trim().toLowerCase();
  const source = String(asset.source_module || "").trim().toLowerCase();
  return category === "test_data" || source === "test_data";
}

const TYPE_FILTERS: Record<string, { label: string; matches: (asset: UploadedAsset) => boolean }> = {
  all: { label: "All files", matches: () => true },
  document: { label: "Documents", matches: (asset) => !isTestData(asset) && isReusableProjectDocument(asset) },
  app: { label: "App files", matches: isMobileBuild },
  test_data: { label: "Test data", matches: isTestData },
};

function errorMessage(reason: unknown, fallback: string) {
  const candidate = reason as { response?: { data?: { detail?: unknown } }; message?: unknown };
  if (typeof candidate?.response?.data?.detail === "string") return candidate.response.data.detail;
  if (reason instanceof Error && reason.message) return reason.message;
  return fallback;
}

function formatDate(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : date.toLocaleString();
}

/** Every file of the project in one list: documents, app files and test data. */
export default function UploadsPage() {
  const queryClient = useQueryClient();
  const { selectedProjectId, selectedProject } = useSelectedProject();
  const [category, setCategory] = useState("all");
  const [error, setError] = useState("");

  const uploadsQuery = useQuery({
    queryKey: ["uploads", selectedProjectId, "repository"],
    queryFn: () => uploadsApi.list({
      project_id: selectedProjectId,
      include_autopilot_usage: true,
    }).then((response) => response.data),
    enabled: Boolean(selectedProjectId),
  });
  const savedInputs = useQuery({
    queryKey: ["autopilot-test-data", selectedProjectId],
    queryFn: () => apiClient.get<SavedAutopilotInput[]>("/autopilot/test-data").then((response) => response.data),
    enabled: Boolean(selectedProjectId),
  });

  const uploadMutation = useMutation({
    mutationFn: ({ file, kind }: { file: File; kind: UploadKind }) => {
      const extension = file.name.split(".").pop()?.toLowerCase() || "";
      return uploadsApi.upload(file, {
        projectId: selectedProjectId,
        sourceModule: kind === "document" ? "repository_documents" : "test_data",
        // A spreadsheet can be a document or test data, so the person says which.
        // App files keep their own category for Autopilot and Test execution.
        category: kind === "document" ? (MOBILE_EXTENSIONS.has(extension) ? undefined : "document") : "test_data",
      });
    },
    onSuccess: async () => {
      setError("");
      await queryClient.invalidateQueries({ queryKey: ["uploads", selectedProjectId] });
      await queryClient.invalidateQueries({ queryKey: ["repository-documents", selectedProjectId] });
      await queryClient.invalidateQueries({ queryKey: ["document-intelligence-assets", selectedProjectId] });
    },
    onError: (reason) => setError(errorMessage(reason, "Upload failed")),
  });

  const deleteMutation = useMutation({
    mutationFn: (id: string) => uploadsApi.remove(id),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ["uploads", selectedProjectId] });
      await queryClient.invalidateQueries({ queryKey: ["repository-documents", selectedProjectId] });
      await queryClient.invalidateQueries({ queryKey: ["document-intelligence-assets", selectedProjectId] });
    },
    onError: (reason) => setError(errorMessage(reason, "Delete failed")),
  });

  const files = useMemo(() => (uploadsQuery.data ?? []).filter((asset) => (
    !isExecutionEvidence(asset) && (isDocumentRepositoryAsset(asset) || isTestData(asset) || asset.used_by_autopilot)
  )), [uploadsQuery.data]);
  const rows = files.filter(TYPE_FILTERS[category].matches);

  if (!selectedProjectId) return <Alert severity="info">Create or select a project from the top bar.</Alert>;

  const uploadFiles = (event: ChangeEvent<HTMLInputElement>, kind: UploadKind) => {
    const incoming = Array.from(event.target.files ?? []);
    const acceptedExtensions = kind === "document" ? new Set([...DOCUMENT_EXTENSIONS, ...MOBILE_EXTENSIONS]) : TEST_DATA_EXTENSIONS;
    const valid = incoming.filter((file) => acceptedExtensions.has(file.name.split(".").pop()?.toLowerCase() || ""));
    const invalid = incoming.filter((file) => !valid.includes(file));
    const oversized = valid.filter((file) => {
      const extension = file.name.split(".").pop()?.toLowerCase() || "";
      const maxMb = MOBILE_EXTENSIONS.has(extension) ? MOBILE_PACKAGE_MAX_UPLOAD_MB : DOCUMENT_MAX_UPLOAD_MB;
      return file.size > maxMb * 1024 * 1024;
    });
    const allowed = valid.filter((file) => !oversized.includes(file));
    const messages: string[] = [];
    if (invalid.length) messages.push(`Skipped ${invalid.map((file) => file.name).join(", ")}. This type of file cannot be added here.`);
    if (oversized.length) messages.push(`Skipped ${oversized.map((file) => file.name).join(", ")}. Documents allow ${DOCUMENT_MAX_UPLOAD_MB} MB; app files allow ${MOBILE_PACKAGE_MAX_UPLOAD_MB} MB.`);
    setError(messages.join(" "));
    allowed.forEach((file) => uploadMutation.mutate({ file, kind }));
    event.target.value = "";
  };

  const download = async (asset: UploadedAsset) => {
    try {
      const response = await uploadsApi.download(asset.id);
      const url = window.URL.createObjectURL(response.data);
      const link = document.createElement("a");
      link.href = url;
      link.download = asset.filename;
      document.body.appendChild(link);
      link.click();
      link.remove();
      window.URL.revokeObjectURL(url);
    } catch (reason) {
      setError(errorMessage(reason, "Download failed"));
    }
  };

  return (
    <Stack spacing={1.5} className="qtxpert-documents-repository">
      <PageHeader
        title="Files"
        description={`Documents, app files and test data for ${selectedProject?.name || "the active project"}. Add a file once, then use it on every page.`}
        actions={<Stack direction={{ xs: "column", sm: "row" }} spacing={1}>
          <Button component="label" variant="outlined" startIcon={<CloudUploadOutlinedIcon />} disabled={uploadMutation.isPending}>
            Add test data
            <input hidden multiple type="file" accept={TEST_DATA_ACCEPT} onChange={(event) => uploadFiles(event, "test_data")} />
          </Button>
          <Button component="label" variant="contained" startIcon={<CloudUploadOutlinedIcon />} disabled={uploadMutation.isPending}>
            Add documents or apps
            <input hidden multiple type="file" accept={DOCUMENT_ACCEPT} onChange={(event) => uploadFiles(event, "document")} />
          </Button>
        </Stack>}
      />

      {error && <Alert severity="error" onClose={() => setError("")}>{error}</Alert>}
      {(uploadMutation.isPending || uploadsQuery.isLoading) && <LinearProgress />}

      <Card variant="outlined">
        <CardContent>
          <Stack direction={{ xs: "column", sm: "row" }} justifyContent="space-between" gap={2} alignItems={{ sm: "center" }}>
            <Box>
              <Typography variant="h6" fontWeight={800}>{rows.length} {rows.length === 1 ? "file" : "files"}</Typography>
              <Typography variant="body2" color="text.secondary">{formatBytes(rows.reduce((total, item) => total + item.size_bytes, 0))} in total</Typography>
            </Box>
            <FormControl size="small" sx={{ minWidth: 190 }}>
              <InputLabel>Type</InputLabel>
              <Select value={category} label="Type" onChange={(event) => setCategory(event.target.value)}>
                {Object.entries(TYPE_FILTERS).map(([value, filter]) => <MenuItem key={value} value={value}>
                  {filter.label} ({files.filter(filter.matches).length})
                </MenuItem>)}
              </Select>
            </FormControl>
          </Stack>

          {uploadsQuery.isError && <Alert severity="error" sx={{ mt: 2 }}>The files of this project could not be loaded.</Alert>}
          {uploadsQuery.isError && !rows.length ? null : !uploadsQuery.isLoading && rows.length === 0 ? (
            <Box sx={{ py: 7, textAlign: "center" }}>
              <FolderOutlinedIcon sx={{ fontSize: 48, color: "text.disabled", mb: 1 }} />
              <Typography fontWeight={700}>{category === "all" ? "No files in this project yet" : "No files of this type"}</Typography>
              <Typography variant="body2" color="text.secondary">Add one with the buttons above.</Typography>
            </Box>
          ) : (
            <TableContainer sx={{ mt: 2 }}>
              <Table size="small" stickyHeader>
                <TableHead><TableRow><TableCell>File</TableCell><TableCell>Type</TableCell><TableCell>Added from</TableCell><TableCell>Size</TableCell><TableCell>Uploaded</TableCell><TableCell>Status</TableCell><TableCell align="right">Actions</TableCell></TableRow></TableHead>
                <TableBody>
                  {rows.map((asset) => (
                    <TableRow key={asset.id} hover>
                      <TableCell sx={{ maxWidth: 330 }}><Typography variant="body2" fontWeight={700} noWrap>{asset.filename}</Typography></TableCell>
                      <TableCell><Chip size="small" variant="outlined" label={isMobileBuild(asset) ? "App file" : isTestData(asset) ? "Test data" : categoryLabel(asset.category)} /></TableCell>
                      <TableCell><Chip size="small" variant="outlined" label={categoryLabel(asset.source_module)} /></TableCell>
                      <TableCell>{formatBytes(asset.size_bytes)}</TableCell>
                      <TableCell sx={{ whiteSpace: "nowrap" }}>{formatDate(asset.created_at)}</TableCell>
                      <TableCell><Chip size="small" color={asset.status === "ready" ? "success" : "warning"} variant="outlined" label={categoryLabel(asset.status)} /></TableCell>
                      <TableCell align="right" sx={{ whiteSpace: "nowrap" }}><Button size="small" startIcon={<DownloadOutlinedIcon />} onClick={() => download(asset)}>Download</Button><Button size="small" color="error" startIcon={<DeleteOutlineOutlinedIcon />} disabled={deleteMutation.isPending} onClick={() => { if (window.confirm(`Delete ${asset.filename} from ${selectedProject?.name || "this project"}?`)) deleteMutation.mutate(asset.id); }}>Delete</Button></TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </CardContent>
      </Card>

      <Card variant="outlined">
        <CardContent>
          <Typography variant="h6" fontWeight={800}>Saved sign-ins and values</Typography>
          <Typography variant="body2" color="text.secondary" sx={{ mb: 1 }}>
            Values are encrypted. Autopilot reuses the last sign-in for the matching app by default.
          </Typography>
          {savedInputs.isLoading && <LinearProgress aria-label="Loading saved inputs" />}
          {savedInputs.isError && <Alert severity="error">Saved sign-ins and values could not be loaded.</Alert>}
          {savedInputs.data?.length === 0 && <Typography variant="body2">Nothing saved yet. Values that you enter in Autopilot appear here.</Typography>}
          {!!savedInputs.data?.length && (
            <TableContainer>
              <Table size="small" aria-label="Saved sign-ins and values">
                <TableHead><TableRow><TableCell>Input</TableCell><TableCell>Application</TableCell><TableCell>Saved</TableCell></TableRow></TableHead>
                <TableBody>
                  {savedInputs.data.map((item) => (
                    <TableRow key={item.id}>
                      <TableCell><Typography variant="body2">{item.label}</Typography>
                        <Typography variant="caption" color="text.secondary">{item.category === "credential" ? "Sign-in input" : "Test data"}</Typography>
                      </TableCell>
                      <TableCell>{item.application}</TableCell>
                      <TableCell>{formatDate(item.updated_at)}</TableCell>
                    </TableRow>
                  ))}
                </TableBody>
              </Table>
            </TableContainer>
          )}
        </CardContent>
      </Card>
    </Stack>
  );
}
