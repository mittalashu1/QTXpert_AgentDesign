interface VersionedSet { title?: string | null; version?: number; is_superseded?: boolean }

/** The version of a test set, unless its name already says it. */
export function testSetVersion(set: VersionedSet) {
  const version = set.version ?? 1;
  const named = new RegExp(`version ${version}\\b`, "i").test(set.title ?? "");
  return `${named ? "" : ` · version ${version}`}${set.is_superseded ? " · older version" : ""}`;
}
