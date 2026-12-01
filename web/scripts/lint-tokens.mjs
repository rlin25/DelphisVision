#!/usr/bin/env node
// npm run lint:tokens (DESIGN-BRIEF "Implementation rules"): every color and size in the app comes
// from design/tokens.css. Fails on any hard-coded color (hex, rgb()/rgba(), hsl()/hsla(), hwb(),
// lab()/lch()/oklab()/oklch()) or raw px length in the CSS/TS/TSX under app/ and components/,
// including Tailwind arbitrary values such as `bg-[#fff]` or `w-[300px]`. Use a token
// (var(--dv-*), a Tailwind theme class such as `bg-surface`), rem, or a calc() over tokens instead.
// Test files (*.test.*) are skipped. Usage: node scripts/lint-tokens.mjs [dir ...]
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const WEB = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const DEFAULT_DIRS = ["app", "components"];
const EXTENSIONS = new Set([".css", ".ts", ".tsx"]);

const RULES = [
  { name: "hex color", re: /#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3,4})(?![0-9a-zA-Z_-])/g },
  { name: "color function", re: /\b(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch)\(/g },
  { name: "raw px", re: /(?<![\w.-])-?(?:\d+\.?\d*|\.\d+)px\b/g },
];

function* walk(dir) {
  for (const name of readdirSync(dir)) {
    if (name === "node_modules" || name.startsWith(".")) continue;
    const full = path.join(dir, name);
    if (statSync(full).isDirectory()) yield* walk(full);
    else if (EXTENSIONS.has(path.extname(name)) && !/\.test\.[jt]sx?$/.test(name)) yield full;
  }
}

/** Every rule hit in `text` as { line, column, rule, match }. */
export function findViolations(text) {
  const hits = [];
  text.split("\n").forEach((line, i) => {
    for (const { name, re } of RULES) {
      for (const m of line.matchAll(re)) hits.push({ line: i + 1, column: m.index + 1, rule: name, match: m[0] });
    }
  });
  return hits;
}

const dirs = process.argv.slice(2).length ? process.argv.slice(2) : DEFAULT_DIRS.map((d) => path.join(WEB, d));
let count = 0;
for (const dir of dirs) {
  for (const file of walk(path.resolve(dir))) {
    for (const hit of findViolations(readFileSync(file, "utf8"))) {
      count++;
      console.error(`${path.relative(process.cwd(), file)}:${hit.line}:${hit.column}  ${hit.rule} "${hit.match}"`);
    }
  }
}
if (count) {
  console.error(`\nlint:tokens: ${count} hard-coded value(s). Use the variables in design/tokens.css.`);
  process.exit(1);
}
console.log(`lint:tokens: no hard-coded colors or px in ${dirs.map((d) => path.relative(WEB, path.resolve(d)) || ".").join(", ")}`);
