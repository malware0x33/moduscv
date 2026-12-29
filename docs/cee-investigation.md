# Explanation Engine WebAssembly RE Report

Date of Analysis: 07/10/2026-18/12/2026
Tools used:

Binaryen wasm-dis version 117 = Converted the WebAssembly module into its text representation.
Python standard library = Parsed the binary structure and indexed the WebAssembly text.
Python protobuf package = Decoded embedded FileDescriptorProto records.
pip = Installed the protobuf dependency for descriptor extraction.
Node.js = Executed the CEE JavaScript loader and direct protocol probes.
models/cee/uci-bridge.js = Connected UCI and protobuf feature requests to the supplied module.
tools/wasm_inventory.py = Generated section, import and export inventories with function and data segment identities.
tools/wasm_proto_inventory.py = Extracted complete embedded protocol descriptors.
tools/wasm_wat_index.py = Indexed direct calls and extracted exported function bodies from the disassembly.
tools/probe_cee_uci.py = Captured UCI declarations, search responses and move classifications.
tools/probe_run_search.js = Captured direct RUN_SEARCH responses and explicit engine pool lookup errors.

I examined how the supplied Explanation Engine module connects to ModusCV 0.1.0. The binary inventories describe its structure and protocol. The execution captures show which requests succeeded, while the integration source explains how ModusCV sends them.

The assessment covers models/cee/explanation-engine.js, models/cee/explanation-engine.wasm and models/cee/uci-bridge.js. The SHA256 values below identify the file contents. The loader and module match the original inventory, but the bridge has changed since the UCI probe.

explanation-engine.js = 131,754 bytes. SHA256 46761f54ffdd6550b3fe90553e3c13d1a49828b3c44b680845afcc20c0666c70
explanation-engine.wasm = 32,922,478 bytes. SHA256 b94aaeec32ee0458aeba42a9d431a15f37c16740c030868c691c0697b3203373
uci-bridge.js = 17,498 bytes. SHA256 3e97915539be08434c1d548fc730adef2ff9d6f563d17b4198e1bf3bc6806b8b

Binary structure comes from docs/cee-inventory.json and the embedded descriptors in docs/cee-protobuf.json. The Binaryen 117 disassembly is indexed in docs/cee-cellgraph.json. Request and response captures are available in docs/cee-uci-probe.json and docs/cee-run-search-probe.json.

Saved inventory and probe paths are relative to the project root and preserve the original analysis locations.

The module uses WebAssembly version 1 and contains 11 sections, with no custom section or name section. Its inventory lists the types, imports and exported interfaces, followed by function body locations. Each section range below includes the header and excludes the end address.

Type section = 0x8 to 0x665. There are 194 signatures.
Import section = 0x665 to 0x1441. All 155 imports are functions, with 145 from env and 10 from WASI.
Function section = 0x1441 to 0x6e38. It declares 22,953 defined functions.
Table, memory and global sections = 0x6e38 to 0x6e66. They define one funcref table with 26,324 entries, one memory and four mutable i32 globals.
Export section = 0x6e66 to 0x7a91. It contains 151 function exports, one table export and one memory export.
Element and data count sections = 0x7a91 to 0x15bff. There is one element segment. The declared data segment count is 4,272.
Code section = 0x15bff to 0x13eac88. Its size is 20,795,529 bytes including the header.
Data section = 0x13eac88 to 0x1f65b6e. It contains 4,272 active segments and ends at the end of the file.

The initial linear memory is 6,176 pages. Its declared maximum is 32,768 pages, with 65,536 bytes per WebAssembly page. These limits describe linear memory capacity, not the host process's total memory consumption. Defined function bodies range from 2 to 1,120,067 bytes.

Function indices count the imports before the module's defined functions. The exported entry points have the following indices.

uci_command = function index 168.
init = function index 170.
CEE_Play = function index 1,681.
CEE_NewFeature = function index 1,694.
CEE_Run = function index 1,699.
malloc = function index 22,238.
free = function index 22,239.

Binaryen 117 produced 1,419,693,238 bytes of WebAssembly text, with SHA256 25a0716a3afd26e2aba5df0a1874a88168cea04b3931943d36e80a57d3621d3c. The available files contain an index and an exported function extract. The full text listing is not included.

The call graph contains all 22,953 defined functions and 97,403 distinct direct call edges. Indirect calls are counted, but their targets remain unresolved. The opcode_counts field counts selected text tokens emitted by the indexing parser. It is not an instruction frequency distribution.

docs/cee-exported-api.wat contains the exported CEE and UCI function bodies selected from the disassembly. It is a function slice rather than a standalone representation of the entire module.

All 22,953 function body hashes match the supplied WASM, as do the 4,272 data segment hashes and 252 descriptor hashes. These matches tie the inventories to the module's bytes. Understanding each function's behaviour still requires analysis beyond a hash comparison.

Node.js receives the KOMODO_TEP factory, which exposes getModule, isInitialized and getLoadTimings. These methods belong to the factory. The returned worker object exposes postMessage and accepts an onmessage callback.

The message shape selects the dispatch path. A string enters the UCI path. A two element array containing a command and Uint8Array enters the protobuf path. An object containing call and args selects an entry in the loader's API map.

CEE_AddArtifact = Add an artefact through the loader wrapper.
CEE_DisableLog = Disable CEE logging.
CEE_DisposeFeature = Dispose of a feature.
CEE_DisposeGame = Dispose of a game.
CEE_EnableLog = Enable CEE logging.
CEE_GetLastMove = Request the last move.
CEE_LoadApplicabilityIndex = Load an applicability index.
CEE_LoadCharmModel = Load a charm model.
CEE_NewFeature = Create a feature.
CEE_Play = Play a move at a game point.
CEE_Run = Run a feature.

The loader map exposes 11 calls from the 26 WASM exports whose names begin with CEE_. The remaining raw exports include lifecycle management and notification handling.

The raw signatures below describe the binary ABI. Offsets identify the start of each function body in the module.

uci_command = (i32) -> void. Body offset 0x128a71.
CEE_Play = (i32, i32) -> i32. Body offset 0x2ec314.
CEE_NewFeature = (i32, i32, i32, i32) -> i32. Body offset 0x2f0f89.
CEE_Run = (i32, i32) -> i32. Body offset 0x2f2f67.
CEE_Stop = (i32, i32) -> void. Body offset 0x2f3b02.
CEE_Join = (i32) -> void. Body offset 0x2f4221.

The i32 parameters belong to the raw WASM interface. The JavaScript wrapper converts higher level arguments into linear memory data and handles the response. A direct caller must reproduce that allocation and marshalling contract. Passing a Python object to the raw CEE_NewFeature signature would not satisfy it.

The protobuf inventory contains 252 recognised, complete FileDescriptorProto records in nine packages. These records define 645 top level messages and 107 top level enums. Seventy eight filenames begin with feature_. No services are defined in the recognised records.

The counts cover recognisable, complete descriptors rather than every message instance or encoded payload in the binary. Sorting the descriptor paths and combining each path with a NUL separator and its raw descriptor bytes produces a manifest with SHA256 7bb83f95760d8516226800fbc8760496d8b37b241e7c91d9adb548954e4b8a3b.

FeatureId in chesscom/explanation_engine/v1/features.proto contains 126 values. The identifiers below omit the common FEATURE_ID_ prefix.

GET_FEN = 13.
GET_GAME_STATE = 14.
LEGAL_MOVES = 19.
MOVE_CLASSIFICATION = 25.
NEW_GAME = 26.
RUN_SEARCH = 29.
CEE_INTERNAL_COMPONENTS = 33.
INIT_ENGINE_POOL = 35.
GAME_REVIEW = 42.
INTERNAL_FEATURE_RUN_SEARCH = 271.
INTERNAL_FEATURE_MAIA_BOT_MOVE = 274.

The FileDescriptorProto for chesscom/explanation_engine/v1/feature_run_search.proto begins at file offset 0x14ff047. It defines RunSearchRequest and RunSearchResponse. Relevant request fields are listed below.

search_parameters = field 1.
null_move_search_parameters = field 2.
game_review_search_settings = field 3.
search_moves = field 4.
stream_results = field 5.
engine_id = field 6.

The first three fields share the search oneof. A request selects one of those alternatives. RunSearchResponse includes evaluations and progress, with fields for aborted, log and is_heartbeat.

The move classification file descriptor begins at offset 0x14fdb35. Its MoveClassificationResponse contains active and alternative results, together with progress and pv_classifications.

BOOK = 1.
BRILLIANT = 2.
GREAT_FIND = 3.
BEST = 4.
EXCELLENT = 5.
GOOD = 6.
INACCURACY = 7.
MISTAKE = 8.
BLUNDER = 9.
MISSED = 10.
FORCED = 11.
TRICKY = 20.

SearchPreset defines Play Bot Standard and Fast, as well as Game Review Fast, Standard, Deep and Maximum. These protocol choices cannot confirm whether a corresponding engine or model has been registered at runtime.

The UCI probe used the supplied WASM bytes through an earlier bridge revision. Its banner reports Explanation Engine 1.130.285. That is the observed UCI identity. Versions of individual embedded components remain unresolved.

The capture contains 102 option declarations, comprising 19 typed UCI options and 83 general or default declarations. Defaults include Engine=Torch, EvalSourceEngine=Komodo, ClassificationV3=false, DefaultNumVariations=2 and HandleContinuations=false. Threads defaults to 1 and has a typed maximum of 1. Typed MultiPV accepts values from 1 to 384.

At the starting position, go depth 2 returned bestmove d2d4 ponder c7c6. With MultiPV set to 4, the capture contains four ranked depth 2 principal variations and the same best move. Each principal variation represents the analysed continuation from one candidate.

The opening classification capture labels d2d4, e2e4 and g1f3 as BOOK. A middlegame request for a2a3 receives GOOD, with d2f1 supplied as a BEST alternative. Those grades apply to the tested positions and search settings.

The current bridge exposes the alternative move. Python checks its legality before the selector considers it. A BEST alternative can therefore enter selection even if it was absent from the initial search candidates.

The direct RUN_SEARCH capture starts from the initial FEN. The request specifies a 300 ms limit and four variations, with engine_id omitted. It returns four evaluations whose first moves are d2d4, e2e4, g1f3 and c2c4. The evaluations include depth and node counts, with scores and principal variations.

The response reports engine enum 11, named ENGINE_TORCH_3 in the embedded Engine definition, and its log identifies Torch master-20260925-87ee25a. No elapsed wall time or Black position test appears in this capture. Response latency for both colours has therefore not been measured here.

Supplying explicit engine_id values of 9 and 11 in two other requests produces errors stating that no engine with the requested ID was added to a pool. In those requests, engine_id addresses a pool entry. It is separate from the Engine enum reported in an evaluation.

I leave engine_id unset in the integration because the captured request succeeds with that field omitted. The explicit pool lookup errors concern a different request path.

The pool error payloads report cee_version 1.211.5, while the UCI banner reports 1.130.285. The captures do not explain this difference, so neither value can be assigned to the whole execution path.

The current bridge creates a game point with NEW_GAME feature 26, then invokes public RUN_SEARCH feature 29. It removes invalid or duplicate move entries from the returned evaluations and preserves the remaining candidate order. Python verifies legality against the supplied FEN.

The successful search response identifies Torch. EvalSourceEngine=Komodo names an evaluation source, without demonstrating a separate Komodo search backend. The binary message Komodo is no longer supported as an internal engine belongs to an internal error path. It does not describe the outcome of every possible external integration.

MODEL_ARCH_MAIA3=4, Maia3 implementation strings and internal Maia bot move feature 274 are present in the binary. Those references alone cannot confirm that a usable Maia3 model has been loaded.

ModusCV selects a separate loading path for each engine. CEE uses the bundled loader and WASM. Maia3 uses models/maia3 through ONNX Runtime. Komodo requires a separate UCI executable. The supplied configuration selects CEE.

The supplied configuration sets Elo to 2800, depth_limit to 16 and strength to null. Top level move_time_ms limits of 300 and 600 milliseconds let the browser sample a search budget for each position.

-e = Override the CEE player rating for one run.
-d = Set a depth limit from 1 to 99.
-s = Select fast, standard, deep or maximum preset mode.
-ml = Override the minimum search time in milliseconds.
-mh = Override the maximum search time in milliseconds.
-ca = Set the requested candidate count. The default is 4.

Python sends Elo through the WhiteElo and BlackElo UCI options, then through the bridge's cee-elo command. The bridge places that value in both players' Rating.rating metadata in NEW_GAME. This describes the implemented request, but the probes provide no evidence that Elo changes search ranking or playing strength.

Explicit search mode sends search_parameters at field 1. Its nested depth_limit is field 1, time_limit_ms is field 3 and the requested variation count is field 4. Depth acts as a ceiling alongside the time cap. The browser does not select the null_move_search_parameters alternative at field 2.

Preset mode uses game_review_search_settings at field 3. Its strength values are FAST=1, STANDARD=2, DEEP=3 and MAXIMUM=4. The bridge sends this alternative instead of explicit depth and time settings. CEE then chooses the budget and variation count. A preset name does not specify a fixed duration.

The configuration loader rejects simultaneous depth and strength settings. Clearing both leaves an explicit time limit without a depth ceiling. The current default combines depth 16 with the sampled time limit.

Search occupies only part of the move cycle. Classification can perform further analysis after RUN_SEARCH. Frame acquisition and board confirmation add latency, followed by the click sequence. The 300 to 600 ms setting is not a limit on total response time.

UciEngine.analyze caches the successful search settings with the FEN. If classifyMoves receives the same FEN, Python sends those settings explicitly with cee-classify. A bare cee-classify command defaults to depth 12 and two variations. The bridge does not inherit a previous cee-search request automatically.

The available captures contain no exact results for internal component queries, direct internal engine selection or Elo retention tests. Depth sweeps and preset timing also remain unverified. Their request fields can be read from the descriptors, but runtime behaviour requires execution captures.

The helper scripts referenced below are not included with the package. These commands document the analysis procedure and require the original scripts at the stated tools paths. The protobuf inventory also requires the protobuf Python package. The structural parser and WAT index use the standard library. Separate output files preserve the original captures for comparison.

.\.venv\Scripts\python.exe -m pip install protobuf
.\.venv\Scripts\python.exe tools\wasm_inventory.py models\cee\explanation-engine.wasm docs\cee-inventory-recheck.json
.\.venv\Scripts\python.exe tools\wasm_proto_inventory.py models\cee\explanation-engine.wasm docs\cee-protobuf-recheck.json

The WAT index was generated with Binaryen wasm-dis version 117. With that executable on PATH, these commands regenerate the listing and derived index. The captured listing exceeds 1.4 GB.

wasm-dis models\cee\explanation-engine.wasm -o full-recheck.wat
.\.venv\Scripts\python.exe tools\wasm_wat_index.py full-recheck.wat docs\cee-inventory-recheck.json docs\cee-cellgraph-recheck.json docs\cee-exported-api-recheck.wat

The following probes execute the bundled engine through Node.js and save new responses.

.\.venv\Scripts\python.exe tools\probe_cee_uci.py docs\cee-uci-probe-recheck.json
node tools\probe_run_search.js docs\cee-run-search-probe-recheck.json

Indirect call targets remain unresolved. Confirming an internal model registration, an Elo effect on strength or a preset's duration requires a separate runtime test that saves both the request and its response.
