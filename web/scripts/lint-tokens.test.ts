// The design-token check (npm run lint:tokens) passes on the app and fails on raw colors and px.
import { execFileSync } from "node:child_process";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SCRIPT = path.join(__dirname, "lint-tokens.mjs");

function run(...dirs: string[]): { code: number; out: string } {
  try {
    const out = execFileSync(process.execPath, [SCRIPT, ...dirs], { encoding: "utf8", stdio: "pipe" });
    return { code: 0, out };
  } catch (e) {
    const err = e as { status: number; stderr: string };
    return { code: err.status, out: err.stderr };
  }
}

describe("lint:tokens", () => {
  it("passes on app/ and components/", () => {
    expect(run()).toMatchObject({ code: 0 });
  });

  it("fails on hex, rgb/hsl and px, in CSS and in Tailwind arbitrary values", () => {
    const dir = mkdtempSync(path.join(tmpdir(), "lint-tokens-"));
    writeFileSync(
      path.join(dir, "bad.css"),
      ".a { color: #e6b04b; }\n.b { background: rgba(0, 0, 0, 0.5); }\n.c { border-color: hsl(10 20% 30%); }\n.d { width: 300px; }\n",
    );
    writeFileSync(path.join(dir, "Bad.tsx"), 'export const X = () => <div className="bg-[#fff] w-[12px]" />;\n');
    writeFileSync(path.join(dir, "ok.css"), ".e { color: var(--dv-gold); width: 18.75rem; padding: calc(var(--dv-s1) * 1.5); }\n");
    writeFileSync(path.join(dir, "skip.test.tsx"), 'const c = "#ffffff";\n');
    const { code, out } = run(dir);
    expect(code).toBe(1);
    for (const hit of ['"#e6b04b"', '"rgba("', '"hsl("', '"300px"', '"#fff"', '"12px"']) expect(out).toContain(hit);
    expect(out).not.toContain("ok.css");
    expect(out).not.toContain("skip.test");
    expect(out).toContain("6 hard-coded value(s)");
  });
});
