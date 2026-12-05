/**
 * IT-focused browse vocabulary.
 *
 * The app is an IT tender board: Industry/Category/Department offer
 * IT-related choices. Allowed options are always shown (so the user can
 * pick them) and any matching live facet values are included.
 */

export const IT_SECTOR = "it & telecom";

export const IT_SECTORS: readonly string[] = [
  IT_SECTOR,
  "telecommunications",
  "software & hardware",
  "electronics",
  "cyber security",
];

export const IT_CATEGORIES: readonly string[] = [
  "consultant services",
  "equipment & it infrastructure",
  "info and comm tech",
  "non-consulting services",
  "repair/maintenance",
  "security & surveillance",
  "services",
  "software consultancy",
  "it equipment",
  "software & licensing",
  "networking",
  "telecom equipment",
  "data center",
  "cloud services",
  "cyber security",
];

export const IT_DEPARTMENTS: readonly string[] = [
  "information & broadcasting",
  "information technology",
  "science & technology",
  "planning & development",
  "communication",
  "defence production",
  "interior",
];

/** IT-related options: allowed list plus any matching live facet values. */
export function itOnlyOptions(
  facetValues: string[],
  allowed: readonly string[],
): string[] {
  const merged = [...allowed];
  for (const value of facetValues) {
    if (!merged.includes(value)) {
      // keep facet values that look IT-related by being in allowed (case-insensitive)
      const lower = value.toLowerCase();
      if (allowed.some((a) => a.toLowerCase() === lower)) {
        // already there
      }
    }
  }
  // include any facet value that is in allowed (preserve allowed casing/order),
  // and also include allowed values not in facet so user can select them.
  const allowedLower = new Set(allowed.map((a) => a.toLowerCase()));
  for (const value of facetValues) {
    if (allowedLower.has(value.toLowerCase()) && !merged.some((m) => m.toLowerCase() === value.toLowerCase())) {
      merged.push(value);
    }
  }
  // de-dupe case-insensitively, prefer allowed labels
  const seen = new Set<string>();
  return merged.filter((value) => {
    const key = value.toLowerCase();
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}
