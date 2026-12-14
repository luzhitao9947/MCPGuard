import { execSync } from "node:child_process";
import { existsSync } from "node:fs";

function incompatible(reason) {
  console.error(reason);
  console.error("请在 WSL 启用 Node 22.21.1 和 npm 10.9.4，再从仓库根目录执行 make web-check。见 docs/course-environment.md。");
  process.exit(1);
}

const [major, minor] = process.versions.node.split(".").map(Number);
if (major < 22 || (major === 22 && minor < 12)) {
  incompatible(`当前 Node ${process.version} 无法同时满足 Vite 7 和本项目的 TypeScript 测试要求。`);
}
// Vite accepts some Node versions that cannot import our .ts tests without extra flags.
try {
  await import("./src/controlReceipt.ts");
} catch (error) {
  incompatible(`Node ${process.version} 不能直接导入 controlReceipt.ts。请检查类型剥离设置和文件内容。\n${error.message}`);
}

let npm;
try {
  npm = execSync("npm --version", { encoding: "utf8", timeout: 30000 }).trim();
} catch {
  incompatible("无法运行 npm --version，请检查 npm 的安装与 PATH。");
}
if (!/^\d+\.\d+\.\d+/.test(npm) || Number(npm.split(".")[0]) < 7) {
  incompatible(`无法确认 npm 兼容版本 3 锁文件，当前版本为 ${npm || "未知"}。`);
}
if (process.argv[2] === "--build" && ["typescript/bin/tsc", "vite/bin/vite.js"].some(
  path => !existsSync(new URL("./node_modules/" + path, import.meta.url)))) {
  console.error("缺少 TypeScript 或 Vite。请从仓库根目录执行 npm --prefix web-admin ci（需包含开发依赖），再执行 make web-build。");
  process.exit(1);
}
console.log(`控制台环境可用 · Node ${process.version} · npm ${npm} · TypeScript 模块导入成功`);
