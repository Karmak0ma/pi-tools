import { expect, it } from "vitest";
import { isProtectedTool } from "../../src/compression/protected.ts";

it.each([
  ["**/other.env", "/work/a/other.env", true],
  ["**/other.env", "a/other.env", true],
  ["**/other.env", "/work/a/another.env", false],
  ["/work/**/key.pem", "/work/key.pem", true],
  ["/work/**/key.pem", "/work/a/b/key.pem", true],
  ["/work/**/key.pem", "/home/key.pem", false],
  ["/work/secret*", "/work/secret/deep.txt", true],
  ["/work/v?.txt", "/work/v1.txt", true],
  ["/work/a.txt", "/work/aXtxt", false],
  ["/work/(x)[1].txt", "/work/(x)[1].txt", true],
])("pattern %s on %s: %s", (pattern, path, expected) => {
  expect(isProtectedTool("read", { path }, { cwd: "/work", protectedFilePatterns: [pattern] })).toBe(expected);
});
