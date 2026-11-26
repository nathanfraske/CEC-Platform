// Launch from the checkout on Linux/macOS or its WSL KiCad environment on Windows.
import { existsSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { spawn } from "node:child_process";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const [name = "board", ...args] = process.argv.slice(2);
const workspaceArgs = process.env.CEC_BOARD_WORKSPACE ? ["--workspace", process.env.CEC_BOARD_WORKSPACE] : [];
const services = {
  board: ["scripts/cec_board.py", ...workspaceArgs, ...(args.length ? args : ["serve"])],
  schematic: ["scripts/cec_sch_mcp.py", ...args],
  layout: ["scripts/cec_agentic_workbench.py", "--workspace", ".cec/campaign", ...args],
  bulk: ["scripts/cec_bulk_workbench.py", "--workspace", ".cec/bulk", ...args],
};
if (!Object.hasOwn(services, name)) {
  console.error("Choose board, schematic, layout or bulk.");
  process.exit(2);
}
let program, argv;
if (process.platform === "win32" && !process.env.CEC_PYTHON) {
  program = "wsl.exe";
  // The script is constant. All user arguments travel as distinct argv elements.
  argv = [...(process.env.CEC_WSL_DISTRO ? ["--distribution", process.env.CEC_WSL_DISTRO] : []),
    "--cd", root, "--exec", "sh", "-c",
    'if test -x .venv/bin/python; then exec .venv/bin/python "$@"; else exec python3 "$@"; fi',
    "cec", ...services[name]];
} else {
  const local = join(root, ".venv", process.platform === "win32" ? "Scripts/python.exe" : "bin/python");
  program = process.env.CEC_PYTHON || (existsSync(local) ? local : "python3");
  argv = services[name];
}
const child = spawn(program, argv, { cwd: root, stdio: "inherit", windowsHide: true });
child.on("error", error => { console.error(error.message); process.exitCode = 1; });
for (const signal of ["SIGINT", "SIGTERM"]) process.on(signal, () => child.kill(signal));
child.on("exit", (code, signal) => { process.exitCode = code ?? (signal ? 1 : 0); });
