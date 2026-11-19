// Build every extension's web surface — each `@ragbits-ext/*` workspace under ../../extensions — so a
// new extension's UI is built without editing a list (ADR 0257: the parts table, not a script, is
// where the set of extensions is written down).
import { execFileSync } from "node:child_process";
import { readFileSync, readdirSync, existsSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const web = join(dirname(fileURLToPath(import.meta.url)), "..");
const extensions = join(web, "..", "..", "extensions");
const names = [];
for (const dist of readdirSync(extensions).sort()) {
    const src = join(extensions, dist, "src", "ragbits", "beta");
    if (!existsSync(src)) continue;
    for (const pkg of readdirSync(src).sort()) {
        const manifest = join(src, pkg, "ui", "package.json");
        if (!existsSync(manifest)) continue;
        const { name, scripts } = JSON.parse(readFileSync(manifest, "utf8"));
        if (name?.startsWith("@ragbits-ext/") && scripts?.build) names.push(name);
    }
}
if (names.length === 0) throw new Error("no extension web surfaces found under ../../extensions");
execFileSync("npm", ["run", "build", ...names.flatMap((name) => ["--workspace", name])], { cwd: web, stdio: "inherit" });
