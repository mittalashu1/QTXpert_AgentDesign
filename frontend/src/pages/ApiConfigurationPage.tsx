import { useMutation, useQuery } from "@tanstack/react-query";
import { Alert, Box, Button, Card, CardContent, LinearProgress, Stack, Typography } from "@mui/material";
import PageHeader from "@/components/PageHeader";
import { useAuth } from "@/contexts/AuthContext";
import { settingsApi } from "@/services/api";
import { apiErrorMessage } from "@/services/apiError";

const PROVIDERS: Record<string, string> = {
  router: "Automatic: a model for each kind of step",
  azure_openai: "Azure OpenAI",
  openai: "OpenAI",
  anthropic: "Anthropic Claude",
  gemini: "Google Gemini",
  bedrock: "AWS Bedrock",
};

function modelLabel(route: string) {
  const separator = route.indexOf(":");
  const provider = separator < 0 ? route : route.slice(0, separator);
  const model = separator < 0 ? "" : route.slice(separator + 1);
  return [PROVIDERS[provider] ?? provider, model === "configured" ? "model set on the server" : model].filter(Boolean).join(", ");
}

/** Shows which AI the server uses. The choice itself is made in the server's own settings. */
export default function ApiConfigurationPage() {
  const { user } = useAuth();
  const allowed = user?.role === "admin" || user?.role === "qa_lead";
  const active = useQuery({
    queryKey: ["active-ai-provider"],
    queryFn: () => settingsApi.activeProvider().then((response) => response.data),
    enabled: allowed,
  });
  const test = useMutation({
    mutationFn: (provider: string) => settingsApi.testProvider(provider).then((response) => response.data),
  });

  return (
    <Stack spacing={2}>
      <PageHeader title="AI provider" description="The AI that QTXpert uses for document reviews and test design." />
      {!allowed && <Alert severity="info">Only administrators and QA leads can see the AI provider.</Alert>}
      {active.isLoading && <LinearProgress />}
      {active.isError && <Alert severity="error">{apiErrorMessage(active.error, "The AI provider could not be loaded.")}</Alert>}
      {active.data && <Card variant="outlined" sx={{ maxWidth: 640 }}>
        <CardContent>
          <Stack spacing={2}>
            <Box>
              <Typography variant="caption" color="text.secondary">In use</Typography>
              <Typography variant="h6">{PROVIDERS[active.data.provider] ?? active.data.provider}</Typography>
            </Box>
            {Object.entries(active.data.routes).map(([step, routes]) => <Box key={step}>
              <Typography variant="subtitle2">{step}</Typography>
              {routes.map((route, index) => <Typography key={route} variant="body2" color="text.secondary">
                {index ? "Then: " : "First: "}{modelLabel(route)}
              </Typography>)}
            </Box>)}
            <Typography variant="body2" color="text.secondary">
              To change the provider, update the server's environment settings and restart it. API keys are kept there and are never shown here.
            </Typography>
            <Button variant="outlined" sx={{ alignSelf: "flex-start" }} disabled={test.isPending} onClick={() => test.mutate(active.data.provider)}>
              {test.isPending ? "Testing…" : "Test connection"}
            </Button>
            {test.data && <Alert severity={test.data.healthy ? "success" : "error"}>
              {test.data.healthy ? "The AI provider answered." : test.data.detail || "The AI provider did not answer."}
            </Alert>}
            {test.isError && <Alert severity="error">{apiErrorMessage(test.error, "The connection could not be tested.")}</Alert>}
          </Stack>
        </CardContent>
      </Card>}
    </Stack>
  );
}
