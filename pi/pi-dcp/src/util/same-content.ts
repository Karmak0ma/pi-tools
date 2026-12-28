import { isPlainObject } from "./canonical-json.ts";

/**
 * Whether two values are plain data with the same content.
 *
 * True guarantees equal fingerprints. False is no statement: it is also the
 * answer for whatever a fingerprint treats specially, which is a class
 * instance, a function, a hole, and an object that occurs more than once in a
 * value. The caller then computes the fingerprint.
 *
 * Comparing is much cheaper than fingerprinting, because equal strings are
 * compared as bytes and neither escaped, copied nor hashed.
 */
export function sameContent(a: unknown, b: unknown): boolean {
  return same(a, b, new Set());
}

function same(a: unknown, b: unknown, seen: Set<object>): boolean {
  if (a === null || b === null || typeof a !== "object" || typeof b !== "object") return a === b && typeof a !== "function";
  if (seen.has(a) || seen.has(b)) return false;
  seen.add(a);
  // `a` and `b` can be one object, which occurs once in each value.
  if (a !== b) seen.add(b);
  if (Array.isArray(a)) {
    if (!Array.isArray(b) || a.length !== b.length) return false;
    for (let index = 0; index < a.length; index++) if (!(index in a && index in b) || !same(a[index], b[index], seen)) return false;
    return true;
  }
  if (!isPlainObject(a) || !isPlainObject(b)) return false;
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length) return false;
  for (const key of keys) if (!Object.hasOwn(b, key) || !same(a[key], b[key], seen)) return false;
  return true;
}

/**
 * A copy that later changes of `value` do not reach. Strings are shared, so it
 * is small. What is not plain data is kept as it is: `sameContent` is false
 * for it anyway.
 */
export function copyPlain(value: unknown, seen = new Map<object, unknown>()): unknown {
  if (value === null || typeof value !== "object") return value;
  if (seen.has(value)) return seen.get(value);
  if (Array.isArray(value)) {
    const copy: unknown[] = new Array(value.length);
    seen.set(value, copy);
    value.forEach((item, index) => { copy[index] = copyPlain(item, seen); });
    return copy;
  }
  if (!isPlainObject(value)) return value;
  // No prototype: a key named __proto__ stays a key.
  const copy: Record<string, unknown> = Object.create(null);
  seen.set(value, copy);
  for (const key of Object.keys(value)) copy[key] = copyPlain(value[key], seen);
  return copy;
}
