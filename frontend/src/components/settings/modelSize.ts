/** A model's size in the unit the Model downloads list uses. */
export const formatMegabytes = (bytes: number): string => `${Math.round(bytes / 1_000_000)} MB`;
