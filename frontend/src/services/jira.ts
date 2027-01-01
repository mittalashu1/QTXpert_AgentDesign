import { settingsApi } from "@/services/api";

export const jiraQuery = {
  queryKey: ["jira-connection"],
  queryFn: () => settingsApi.jira().then((response) => response.data),
  staleTime: 60_000,
};
