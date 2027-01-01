import { useCallback } from "react";
import { useQuery } from "@tanstack/react-query";
import { localRunnersApi } from "@/services/api";
import type { LocalDeviceRunner } from "@/types/domain";

export interface PairedDevice { runnerId: string; serial: string; value: string; label: string }

/** The user's connected laptops, which serve all of their projects, and the phones on them. */
export function useLaptops(selectedValue = "") {
  const query = useQuery({
    queryKey: ["laptops"],
    queryFn: () => localRunnersApi.list().then((response) => response.data),
    refetchOnWindowFocus: true,
    refetchInterval: 15000,
  });
  const laptops: LocalDeviceRunner[] = query.data ?? [];
  const online = laptops.filter((laptop) => laptop.status === "online");
  const ready = online.filter((laptop) => laptop.autopilot_android && laptop.platforms.includes("android"));
  const devices: PairedDevice[] = [];
  const phones = new Set<string>();
  // A laptop that was paired with several projects reports its phone once for each.
  // Keep the selected entry, otherwise the newest.
  const all = ready.flatMap((laptop) => laptop.devices.map((serial) => ({
    runnerId: laptop.id, serial, value: `${laptop.id}/${serial}`, label: `${laptop.name} · ${serial}`,
  })));
  for (const device of [...all.filter((item) => item.value === selectedValue), ...all]) {
    if (phones.has(device.label)) continue;
    phones.add(device.label);
    devices.push(device);
  }
  return { query, laptops, online, ready, devices };
}

/** Names a phone by its laptop, because the laptop reports only the phone's serial number. */
export function usePhoneName() {
  const { data } = useQuery({
    queryKey: ["laptops"],
    queryFn: () => localRunnersApi.list().then((response) => response.data),
    staleTime: 60_000,
  });
  return useCallback((provider: string | null | undefined, device: string | null | undefined) => {
    if (provider !== "local_runner") return device || provider || "";
    const laptop = data?.find((item) => device && item.devices.includes(device));
    if (laptop) return `Phone on ${laptop.name}`;
    return device ? `Phone ending ${device.slice(-4)}` : "Phone on your laptop";
  }, [data]);
}
