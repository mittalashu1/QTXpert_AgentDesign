import { storedProjectId } from "@/services/selectedProject";
import axios, { AxiosError, InternalAxiosRequestConfig } from "axios";

export const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || "/api/v1";
const BASE_URL = API_BASE_URL;

export const apiClient = axios.create({ baseURL: BASE_URL });

apiClient.interceptors.request.use((config: InternalAxiosRequestConfig) => {
  const token = localStorage.getItem("qtxpert-access-token");
  const projectId = storedProjectId();
  if (config.headers) {
    if (token) config.headers.Authorization = `Bearer ${token}`;
    if (projectId) config.headers["X-QTXpert-Project-ID"] = projectId;
  }
  return config;
});

let refreshInFlight: Promise<string> | null = null;

async function refreshAccessToken(): Promise<string> {
  const refreshToken = localStorage.getItem("qtxpert-refresh-token");
  if (!refreshToken) throw new Error("No refresh token available");
  const response = await axios.post(`${BASE_URL}/auth/refresh`, {
    refresh_token: refreshToken,
  });
  localStorage.setItem("qtxpert-access-token", response.data.access_token);
  localStorage.setItem("qtxpert-refresh-token", response.data.refresh_token);
  return response.data.access_token;
}

apiClient.interceptors.response.use(
  (response) => response,
  async (error: AxiosError) => {
    const originalRequest = error.config as InternalAxiosRequestConfig & { _retry?: boolean };
    const requestUrl = originalRequest?.url || "";
    const isAuthBootstrapRequest = requestUrl.includes("/auth/login") || requestUrl.includes("/auth/refresh");
    if (error.response?.status === 401 && originalRequest && !originalRequest._retry && !isAuthBootstrapRequest) {
      originalRequest._retry = true;
      try {
        refreshInFlight = refreshInFlight || refreshAccessToken();
        const newToken = await refreshInFlight;
        refreshInFlight = null;
        if (originalRequest.headers) {
          originalRequest.headers.Authorization = `Bearer ${newToken}`;
        }
        return apiClient(originalRequest);
      } catch (refreshError) {
        refreshInFlight = null;
        const refreshStatus = axios.isAxiosError(refreshError) ? refreshError.response?.status : undefined;
        // A restart, network blip, or 5xx from Neon must not destroy a valid
        // session. Only a definitive refresh rejection invalidates tokens.
        if (refreshStatus === 401 || refreshStatus === 403) {
          localStorage.removeItem("qtxpert-access-token");
          localStorage.removeItem("qtxpert-refresh-token");
          window.location.href = "/login";
        }
        return Promise.reject(refreshError);
      }
    }
    return Promise.reject(error);
  }
);
