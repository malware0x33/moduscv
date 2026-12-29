# ModusCV implementation changelog

Version 0.1.0
Release status = Unreleased.

# Board detection and coordinates

* Added square contour detection checked against alternating LAB colours and perimeter edge alignment. Expected geometry guides selection when several candidates are present.

* Added an edge density fallback that validates previous board geometry before searching for another checkerboard candidate. Perimeter refinement reduces selection of an inset rectangle.

* Reworked tile reading into occupancy and colour classification for all 64 squares. Background samples and silhouette checks reduce false readings from highlights, coordinates and cursor effects.

* Preserved piece identities through legal chess tracking instead of assigning a generic pawn type to occupied squares. Bootstrap accepts the standard opening or a unique first legal move after White has played.

* Resolved orientation from home rank piece colours. Opening synchronisation checks orientation again for each game, allowing the controlled side to change between White and Black.

* Aligned image and mouse coordinates through per monitor DPI awareness, physical client geometry and client image cropping. Click targets are checked against client bounds and the receiving root window.

* Restricted click jitter to finite values satisfying 0 <= value < 0.25. Both CLI validation and square coordinate calculation enforce this interval.

Capture and cursor control

* Added asynchronous Windows Graphics Capture as the default stream mode. Capture suppresses the cursor and border and requests a 33 ms minimum update interval. This does not guarantee a particular frame rate.

* Retained MSS capture as screenshot mode. Both paths provide BGR client images to the same OpenCV board interpretation code.

* Added frame sequence identifiers. Cached stream reads retain their sequence and cannot count as independent evidence of a move.

* Added freshness checks and one restart for stale or finished capture sessions. An explicit stream closure reported as OSError fails immediately. Normal reads use a 1.5 second age limit and a 2 second wait. Capture immediately before a move requests a frame no older than 0.5 seconds.

* Added capture shutdown and resource cleanup. Waiting readers are notified when a stream closes or fails.

* Added occlusion checks for MSS screenshots and receiving window validation for clicks in both modes. Stream reads validate geometry and freshness without performing the screenshot exposure check.

* Changed cursor movement to smoothstep interpolation towards the selected square. Movement uses 2 to 18 steps over approximately 0.06 to 0.14 seconds before the click sequence.

Startup and repeated games

* Set the startup URL to https://www.chess.com/play/. Launch creates a new maximised Chrome Incognito window using Chrome's default profile directory.

* Added attachment to the newly launched window handle, avoiding accidental selection of a larger existing Chrome window. Existing window attachment remains available through -nl and the title filter.

* Added OpenCV recognition of Play Online, the time selector and the expanded menu. Supported intervals are 1, 3 and 10 minutes.

* Added duration glyph and menu row checks. The selected time must be confirmed before Start Game. Expanded menu detection prevents repeated opening and closing without selecting a duration.

* Added retries for missed interface clicks. Play Online retries after 5 seconds, time controls after 2 seconds, Start Game after 10 seconds and New X min after 8 seconds.

* Added result recognition for You Won, colour win headings and draws. Result confirmation clears pending move state before another game begins.

* Added -cl with an optional 1, 3 or 10 minute value for interval selection and repeated games. A bare -cl retains the selected interval. The -ci option selects only the first game's interval.

Position tracking and recovery

* Separated legal move matching from committing a transition. Unchanged, incomplete or ambiguous readings do not silently replace the tracked position.

* Added opponent move stability checks requiring three distinct frame sequences spanning at least 0.6 seconds. Intermediate animation squares therefore cannot be accepted from repeated cached frames.

* Added recovery when the controlled move and a rapid opponent reply occur between clear frames. Pending reply confirmation uses three observations spanning at least 0.6 seconds within a 5 second window.

* Added general recovery for a unique pair of legal moves. Failed two ply searches are cached for an unchanged observation signature, avoiding repeated searches on every frame.

* Changed noisy frame handling so more than 32 occupied squares does not switch an active game into waiting for a new opening. Invalid tile counts and excess occupancy are rejected while retaining the position.

* Added 10 active second diagnostics for persistent invalid tile readings, unmatched changed boards and legal observations that never become stable. Unresolved changed observations after a pending nonpromotion move also have a confirmation deadline.

* Retained retries when a sent move leaves the observed board unchanged. A missed ordinary move can be retried after 5 seconds rather than being committed without confirmation.

* Added a fresh board check after analysis and reaction delay. Result panels, setup screens, invalid bounds or a changed occupancy map cancel a stale move before the first click.

* Added a board recheck after pausing between source and destination clicks. The destination is withheld when the resumed view no longer matches the tracked position.

* Added a retry limit for empty or illegal candidate output. One further analysis is permitted before a diagnostic is raised on the second failed result.

Pawn promotion

* Normalised controlled pawn promotions to queens so the selected move agrees with the promotion interface action.

* Added OpenCV picker detection from changes in at least three of four destination column tiles. Queen selection uses edge correlation with a confidence threshold and separation from the next match.

* Added selection retries after 0.75 seconds, increasing to 2 seconds after repeated attempts. A persistent pending queen promotion has a 15 active second confirmation deadline.

* Added opponent promotion recognition using captured piece references. At least two same colour reference types are required. Complete reference sets use a 0.48 correlation threshold, incomplete sets use 0.62, and both require a 0.08 lead over the next match.

* Removed the requirement that all four promotion references be available before any result can be returned. Stable known board frames can fill missing reference groups without replacing existing templates.

Pause and response timing

* Added global P handling with polling every 30 ms. Held key repetition is suppressed so one press cannot repeatedly toggle execution.

* Added an active elapsed time clock that excludes paused intervals. Reaction waits and recovery deadlines use this clock.

* Changed opponent timing to start when the controlled destination click completes and end at the first visual evidence of the reply. Later confirmation frames do not extend the measured response.

* Retained positive response samples below 120 seconds, with six recent samples by default. Speed estimation uses the smaller of the recent mean and latest sample so a sudden fast reply reduces the next target promptly.

* Changed automatic timing to target a move 10,000 ms sooner than the measured response, clipped at zero. This is a per move target rather than a total clock lead.

* Counted engine processing and elapsed turn time towards the response target, including click overhead. White's first move uses a separate target range of 300 to 500 ms.

* Retained the configured reaction delay range when opponent timing is unavailable or automatic speed control is disabled.

CEE search and classification

* Added Node.js loading of the supplied CEE JavaScript and WASM through models/cee/uci-bridge.js. models/cee/main.js provides the command line loader path.

* Integrated NEW_GAME feature 26 and public RUN_SEARCH feature 29. The working request omits engine_id, avoiding the external pool lookup produced by an explicit ID.

* Added protobuf request construction and evaluation decoding. Responses expose candidates with principal variations, scores, depth and node counts. Incomplete move entries and duplicates are filtered.

* Added Python legality checks for the best move and candidates before browser selection.

* Integrated MOVE_CLASSIFICATION feature 25. A BEST alternative outside the original candidates enters selection only after its legality is checked.

* Added shared search settings for classification. Successful analysis caches the FEN with its time, variation count and depth or preset. Those settings are forwarded only when classification receives the same position.

* Retained the standalone cee-classify default of depth 12 and two variations when explicit classification settings are absent.

* Added explicit depth and time controls. The supplied CEE configuration now uses depth 16 with a sampled search budget of 300 to 600 ms and requests four candidates.

* Changed the supplied CEE rating from the earlier 3500 setting to 2800. Python sends WhiteElo, BlackElo and cee-elo, and the bridge supplies both NEW_GAME player rating fields. An effect on search strength remains unverified.

* Added fast, standard, deep and maximum presets. Preset mode sends strength instead of explicit depth, time and variation settings. Configuration rejects simultaneous depth and preset selection.

* Added a background stdout reader and monotonic response deadlines. Timeouts, closed output or broken pipes can trigger one process restart and retry. Malformed responses and feature errors are reported without treating every failure as recoverable.

* Added subprocess cleanup after failed initialisation, timeout and normal shutdown.

Move selection

* Added configurable probability ranges under engine.cee.grade_probabilities.

* Best = 10 to 18 percent.
* GreatFind = 6 to 12 percent.
* Excellent = 18 to 24 percent.
* Brilliant = 10 to 18 percent.
* Good = 36 to 48 percent.

* The selector draws integer weights once per position, totalling 100. Allocation order is randomised. Unavailable grades are excluded from the weighted draw, and the selected grade uses its first candidate in engine order.

* Cached weights and the selected move across repeated frames of the same position and missed click retries. The draw is per position, not per capture.

* Retained Book and Forced as fallback grades when no weighted grade is available.

* Added -gc for the older priority policy, which prefers Best, Brilliant, Great and Excellent before Book, Forced and probabilistic Good.

* Added a fallback with a deadline when no eligible move is selected. After one active second, the loop can classify up to eight additional legal moves compatible with queen selection, using a 4 second deadline without a restart retry. Continued failure produces a position and grade diagnostic.

Maia3 and external Komodo

* Added the supplied Maia3 ONNX model as a separate local backend. It is not treated as a confirmed model registration inside CEE.

* Added manifest and schema validation. Model size, file hashes and vocabulary uniqueness are checked before inference, followed by ONNX tensor name, type and shape validation.

* Implemented eight history positions encoded as 64 squares with 96 features. Short histories repeat the oldest available position. Black positions mirror the board and colours, with move ranks mapped back to the original orientation.

* Added finite logit checks and legal move probability normalisation. Underpromotions are excluded to match queen selection.

* Configured ONNX Runtime with CPUExecutionProvider and intra_op_num_threads set to 2. The common movetime argument is accepted but does not control the single inference pass.

* Added rating inputs from 0 to 5000. The supplied Maia3 settings are self_elo 3500 and opponent_elo 1500.

* Added external Komodo executable selection and identity checks accepting Komodo or Dragon banners. This path currently returns one best move candidate.

Configuration and CLI

* Added config.yaml selection of capture mode and engine backend. Relative executable and model paths resolve from the configuration file directory.

* Added move_time_ms with defaults of 300 and 600 milliseconds. Endpoints must be ordered integers from 1 to 600000. Equal values produce a fixed budget.

* Added independent CLI overrides for either endpoint. Validation occurs after YAML defaults and explicit values have been combined.

* Added checks for depth, rating and candidate count, together with feasible grade ranges. Timing sample windows require at least one slot. Jitter rejects nonfinite or out of range values.

* Replaced earlier long option names and longer aliases with 24 distinct one or two letter options.

* -h = Show help.
* -c = Select a configuration file.
* -l = Launch Chrome.
* -nl = Attach to an existing Chrome window.
* -t = Set the window title filter.
* -e = Override CEE Elo.
* -d = Override CEE depth.
* -s = Select a CEE preset.
* -ml = Override minimum search time.
* -mh = Override maximum search time.
* -ca = Request candidate count.
* -gc = Select the older grade priority policy and Good probability.
* -dl = Set minimum reaction delay.
* -dh = Set maximum reaction delay.
* -fl = Set minimum first White move target.
* -fh = Set maximum first White move target.
* -m = Enable automatic speed matching.
* -sw = Set the timing sample window.
* -ns = Disable automatic speed control.
* -j = Set click jitter.
* -sp = Set the source to destination click pause.
* -cl = Select an interval and repeat games.
* -ci = Select the initial interval.
* -v = Enable detailed logs.

* Added rejection of removed longer option names before argparse can interpret them as grouped short options.

Protocol documentation

* Documented installation, CLI options, engine configuration and operating limits in README.md.

* Corrected bridge identities, defaults and protocol descriptions in docs/cee-investigation.md, separating source behaviour from measured probe results.

* Corrected the distinction between the loader factory and its worker object. Documented raw WASM ABI signatures separately from wrapper argument handling.

* Documented that pool engine_id values differ from the engine enum in an evaluation. Preserved the UCI banner and error payload version values separately because their difference remains unexplained.

* Removed unsupported elapsed time and backend availability conclusions. Retained structure counts and descriptor identities matching the supplied module.

* docs/cee-inventory.json = Section structure, imports, exports, function locations and data segment identities.
* docs/cee-cellgraph.json = Defined functions and direct call edges, with indirect targets unresolved.
* docs/cee-exported-api.wat = Exported CEE and UCI function bodies rather than the full module.
* docs/cee-protobuf.json = Recognised complete embedded protocol descriptors.
* docs/cee-run-search-probe.json = Direct search responses and explicit pool lookup errors.
* docs/cee-uci-probe.json = UCI declarations, search output and classification examples.
* docs/cee-investigation.md = Engineering interpretation and limits of those records.

Implementation file map

* src/moduscv/__init__.py = Package marker.
* src/moduscv/engine.py = CEE and external UCI process communication, candidate validation and classification requests.
* src/moduscv/humanize.py = Uniform millisecond sampling and clamped Gaussian reaction delays.
* src/moduscv/maia3_engine.py = Asset validation, position encoding and local ONNX policy inference.
* src/moduscv/state_tracker.py = Opening bootstrap, legal move matching and recovery from occupancy observations.
* src/moduscv/web/__init__.py = Browser package marker.
* src/moduscv/web/app.py = Startup, gameplay state, timing, pause handling and CLI parsing.
* src/moduscv/web/board_geometry.py = Board detection, perimeter refinement and algebraic square coordinates.
* src/moduscv/web/chrome_runner.py = Chrome discovery and Incognito launch.
* src/moduscv/web/config.py = YAML loading, runtime path resolution and configuration validation.
* src/moduscv/web/move_selection.py = Grade weight sampling and candidate selection policies.
* src/moduscv/web/promotion_vision.py = Promotion picker matching and promoted piece reference comparison.
* src/moduscv/web/screen_capture.py = Windows capture, stream sequences, physical geometry and mouse delivery.
* src/moduscv/web/startup_vision.py = Play Online and time control recognition.
* src/moduscv/web/assets = Reference images used by the OpenCV detectors.
* models/cee = Supplied loader and WASM with the project bridge and CLI shim.
* models/maia3 = ONNX model, manifest, move vocabulary and model licence.
* config.yaml = Selected backend, capture mode, timing range and engine policy settings.
* pyproject.toml = Package metadata, dependencies, entry point and build configuration.
* setup.py = Runtime asset inclusion during package assembly.
* MANIFEST.in = Source distribution inclusion of configuration, licence and model files.
* LICENCE.txt = Educational use and no sale terms for original project material.
* README.md = Installation, operation and engineering constraints.

Packaging and licence

* Configured pyproject.toml with the moduscv identity, command entry point and README description metadata.

* Added assembly of config.yaml, four CEE files and four Maia3 files through setup.py. Required runtime assets are checked during the build.

* Retained package data inclusion for reference images in src/moduscv/web/assets.

* Added LICENCE.txt for original material owned by jag. It permits free educational use, modification and free sharing, with restrictions on sales, paid access and paid software bundling.

* Added the licence to package metadata and MANIFEST.in. A wheel check confirmed that it is included unchanged and that the Maia3 licence remains present.

* Documented separate third party terms. The custom grant does not replace GPL or AGPL permissions or establish redistribution permission for bundled CEE files.

Validation and remaining limits

* Regression run completed with 336 passed and 16 skipped. Skipped cases required unavailable archived screenshots.

* An independently extracted wheel resolved its bundled runtime files. CEE and Maia3 each returned legal opening candidates during package checks.

* The implementation has no application premove system, CUDA inference path or video file recorder. Stream mode processes live frames without creating a recording.

* General piece type recognition from arbitrary midgame images is not implemented. Tracking depends on a recognised opening and subsequent legal transitions.

* No board, occluded window and unresolved opening states can still wait for a usable view. The implemented deadlines do not cover every possible wait.

* CEE search accepts up to 384 requested lines, while one classification command accepts at most 64 unique moves. Classification batching is absent.

* Search budgets exclude classification, capture and clicks. Preset names do not guarantee fixed response times.

* Full live match validation and redistribution clearance for the bundled package remain outstanding.
