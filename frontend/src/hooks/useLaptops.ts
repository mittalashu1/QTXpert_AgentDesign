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
