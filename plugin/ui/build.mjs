import { readFileSync, writeFileSync, mkdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const __dirname = dirname(fileURLToPath(import.meta.url));
const outDir = resolve(__dirname, "dist");
mkdirSync(outDir, { recursive: true });

const jsResult = await build({
  entryPoints: [resolve(__dirname, "src", "app.js")],
  bundle: true,
  minify: true,
  format: "iife",
  platform: "browser",
  target: "es2020",
  write: false,
});

const jsCode = jsResult.outputFiles[0].text;
const cssCode = readFileSync(resolve(__dirname, "src", "styles.css"), "utf8");

const html = `<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Family Quota Guard</title>
  <style>${cssCode}</style>
</head>
<body>
  <div id="root"><div class="loading">Загрузка Family Quota Guard...</div></div>
  <script>${jsCode}</script>
</body>
</html>
`;

writeFileSync(resolve(outDir, "app.html"), html, "utf8");
console.log("Built dist/app.html:", Buffer.byteLength(html, "utf8"), "bytes");
