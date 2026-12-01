// Genesis-WordGen .gwm models, running entirely in the page.
//
// A .gwm bundle carries its own word list, knowledge records, vocabulary and
// counted (context -> next token) cells, but it still needs the Genesis-WordGen
// code to execute. That code is the Python package vendored in js/wordgen/, and
// Pyodide provides CPython in WebAssembly, so choosing a .gwm file is all a
// visitor has to do: no local server, no install. The file never leaves the
// browser.
(function (global) {
    "use strict";

    const PYODIDE_VERSION = "0.26.4";
    const PYODIDE_CDN = "https://cdn.jsdelivr.net/pyodide/v" + PYODIDE_VERSION + "/full/";
    const SELF_URL = (typeof document !== "undefined" && document.currentScript && document.currentScript.src)
        ? document.currentScript.src
        : "https://xpdevs.github.io/Genesis-AI/js/gwm.js";
    const ASSET_BASE = SELF_URL.replace(/[^/]*$/, "");        // .../js/
    const ENGINE_BASE = ASSET_BASE + "wordgen/";
    const RUNNER_URL = ASSET_BASE + "gwm_runner.py";
    const HOME = "/genesis-ai";
    const MODEL_PATH = HOME + "/model.gwm";

    let runtimePromise = null;
    let model = null;

    function loadScript(src) {
        return new Promise((resolve, reject) => {
            const script = document.createElement("script");
            script.src = src;
            script.onload = () => resolve();
            script.onerror = () => reject(new Error("The Python runtime could not be downloaded."));
            document.head.appendChild(script);
        });
    }

    async function fetchText(url) {
        const response = await fetch(url);
        if (!response.ok) throw new Error(`Could not load ${url} (${response.status}).`);
        return response.text();
    }

    function lastLine(error) {
        const message = String((error && error.message) || error || "");
        const lines = message.split("\n").map(line => line.trim()).filter(Boolean);
        return lines.length ? lines[lines.length - 1] : "unknown error";
    }

    async function ensureRuntime(report) {
        if (runtimePromise) return runtimePromise;
        runtimePromise = (async () => {
            if (typeof global.loadPyodide !== "function") {
                report && report("Downloading the Python runtime (about 10 MB, once)...");
                await loadScript(PYODIDE_CDN + "pyodide.js");
                if (typeof global.loadPyodide !== "function") throw new Error("The Python runtime did not start.");
            }
            report && report("Starting the Python runtime...");
            const pyodide = await global.loadPyodide({ indexURL: PYODIDE_CDN });

            const files = JSON.parse(await fetchText(ENGINE_BASE + "files.json"));
            report && report(`Installing the Genesis-WordGen engine (${files.length} modules)...`);
            pyodide.FS.mkdirTree(HOME + "/wordgen");
            for (const name of files) {
                const response = await fetch(ENGINE_BASE + name);
                if (!response.ok) {
                    const hint = (response.status === 404 && name.startsWith("_"))
                        ? " Files beginning with an underscore are skipped by Jekyll on GitHub Pages; the repository's .nojekyll file stops that, so make sure it is deployed."
                        : "";
                    throw new Error(`Missing engine file wordgen/${name} (${response.status}).${hint}`);
                }
                pyodide.FS.writeFile(`${HOME}/wordgen/${name}`, new Uint8Array(await response.arrayBuffer()));
            }
            pyodide.FS.writeFile(`${HOME}/gwm_runner.py`, await fetchText(RUNNER_URL));
            pyodide.runPython(`import sys\nif "${HOME}" not in sys.path:\n    sys.path.insert(0, "${HOME}")`);
            const runner = pyodide.runPython("import gwm_runner\ngwm_runner");
            return { pyodide, runner };
        })();
        try {
            return await runtimePromise;
        } catch (error) {
            runtimePromise = null;
            throw error;
        }
    }

    // Open an uploaded .gwm bundle as the active engine.
    async function load(file, report) {
        if (!file) throw new Error("Choose a .gwm model file first.");
        if (!/\.gwm$/i.test(file.name || "")) throw new Error("That is not a .gwm model file.");
        const { pyodide, runner } = await ensureRuntime(report);
        report && report(`Opening ${file.name} (${(file.size / 1048576).toFixed(1)} MB)...`);
        pyodide.FS.writeFile(MODEL_PATH, new Uint8Array(await file.arrayBuffer()));
        let health;
        try {
            health = JSON.parse(runner.load(MODEL_PATH));
        } catch (error) {
            throw new Error(`That model file could not be opened: ${lastLine(error)}`);
        }
        model = Object.assign({}, health, { file: file.name, model_file: file.name, bytes: file.size });
        return model;
    }

    // One conversation turn. The engine keeps the dialogue state itself.
    async function chat(message) {
        if (!model) throw new Error("Load a .gwm model file first.");
        const { runner } = await ensureRuntime(null);
        let payload;
        try {
            payload = JSON.parse(runner.chat(String(message == null ? "" : message)));
        } catch (error) {
            throw new Error(`The engine could not answer that turn: ${lastLine(error)}`);
        }
        if (payload.capacity) model.capacity = payload.capacity;
        return payload;
    }

    // Forget the dialogue state (used when a new chat is started).
    function reset() {
        if (!model) return false;
        try {
            runtimePromise.then(({ runner }) => runner.reset()).catch(() => {});
            return true;
        } catch (error) {
            return false;
        }
    }

    global.GWM = {
        load,
        chat,
        reset,
        isLoaded: () => !!model,
        info: () => model,
        version: PYODIDE_VERSION
    };
})(typeof window !== "undefined" ? window : globalThis);
