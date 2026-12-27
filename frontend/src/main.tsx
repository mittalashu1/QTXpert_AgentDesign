import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { MutationCache, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createBrowserRouter, RouterProvider } from "react-router-dom";
import { AuthProvider } from "@/contexts/AuthContext";
import { ThemeModeProvider } from "@/contexts/ThemeModeContext";
import App from "@/App";
import { announceRefusal } from "@/services/accessNotice";
import { retryDelay, retryQuery } from "@/services/queryRetry";

const queryClient = new QueryClient({
  mutationCache: new MutationCache({ onError: announceRefusal }),
  defaultOptions: { queries: { retry: retryQuery, retryDelay, refetchOnWindowFocus: false } },
});

// A data router, so that a page can hold navigation while it has unsaved edits.
const router = createBrowserRouter([{
  path: "*",
  element: (
    <ThemeModeProvider>
      <QueryClientProvider client={queryClient}>
        <AuthProvider>
          <App />
        </AuthProvider>
      </QueryClientProvider>
    </ThemeModeProvider>
  ),
}]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>
);
