import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const cfRoot = resolve(__dirname, "..");
const srcHtmlPath = resolve(cfRoot, "..", "server", "web_admin.html");
const outPath = resolve(cfRoot, "src", "web_admin_html.js");

mkdirSync(resolve(cfRoot, "src"), { recursive: true });
const html = readFileSync(srcHtmlPath, "utf8");
const content = `// Auto-generated from ../server/web_admin.html\nexport const WEB_ADMIN_HTML = ${JSON.stringify(html)};\n`;
writeFileSync(outPath, content, "utf8");
console.log("Synced web_admin_html.js:", Buffer.byteLength(content, "utf8"), "bytes");
