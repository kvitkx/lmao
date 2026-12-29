// Layout of a parameter card: the order of its two-column grid.

const ORDER = ["temperature", "seed", "context_length", "max_output_tokens", "top_p", "top_k", "think"];

// Unknown keys keep their own order, after the known ones.
export function orderFields<T extends { key: string }>(fields: readonly T[]): T[] {
    const rank = ({ key }: T): number => (ORDER.indexOf(key) + ORDER.length + 1) % (ORDER.length + 1);
    return fields.toSorted((a, b) => rank(a) - rank(b));
}

// A range input puts its thumb in the middle for text such as "default".
export const sliderValue = (value: unknown): number => Number.parseFloat(String(value)) || 0;

export const readout = (value: unknown): string =>
    Number.isFinite(Number.parseFloat(String(value))) ? Number(value).toFixed(2) : String(value);
