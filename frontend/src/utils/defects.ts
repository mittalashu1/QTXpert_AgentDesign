import type { Defect } from "@/types/domain";

export function isDefectOpen(defect: Defect) {
  return defect.status === "open" || defect.status === "in_progress";
}
