// Run the CEE loader through its command line path, even when Node loads this
// file as a module.
const fs = require("fs");
const path = require("path");
const Module = require("module");

const MODULE_PATH = path.join(__dirname, "explanation-engine.js");
const src = fs.readFileSync(MODULE_PATH, "utf8");
const patched = src.replace("require.main===module?", "true?");

const m = new Module(MODULE_PATH, null);
m.filename = MODULE_PATH;
m.paths = Module._nodeModulePaths(path.dirname(MODULE_PATH));
m._compile(patched, MODULE_PATH);
