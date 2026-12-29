ModusCV by jag

ModusCV 0.1.0 is a bot used to control a Chess.com board in Chrome from OpenCV observations. The application converts board pixels into a tracked chess position, requests a move from the configured engine and delivers the source and destination clicks. It confirms the resulting position before advancing its internal state. Board orientation determines whether the controlled side is White or Black.

Original ModusCV material owned by jag is covered by LICENCE.txt. It permits free educational use and modification, with free redistribution under the same terms. Selling copies, charging for access or including that material in a paid software product requires separate written permission.

Third-party models, engine files and dependencies retain their own terms. python-chess uses GPL version 3 or later, and Maia3's manifest specifies AGPL version 3. Those terms permit sales and cannot be replaced with this project's no sale restriction. No redistribution licence has been identified for the bundled CEE files. The custom licence does not establish permission to distribute the current combined package.

The browser loop is in src/moduscv/web/app.py. board_geometry.py locates the board and maps squares to image coordinates. screen_capture.py handles frame acquisition and mouse input, while src/moduscv/engine.py handles engine requests. The position tracker applies legal transitions to the observed occupancy and piece colours. This design depends on a clear opening position and subsequent observations that can be reconciled with legal chess moves.

The application requires Windows with Google Chrome and Python 3.11 or newer. The bundled CEE path also requires Node.js. For local development, I use an editable installation from PowerShell in the project folder.

python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
node -v

The editable installation imports the source from this folder. Python and config.yaml changes take effect after restarting ModusCV. Recompilation is unnecessary. A regular pip install . builds and installs a wheel containing config.yaml and both supplied model folders.

The following commands select 1, 3 or 10 minute games and enable another game after each result.

.\.venv\Scripts\moduscv.exe -v -cl 1
.\.venv\Scripts\moduscv.exe -v -cl 3
.\.venv\Scripts\moduscv.exe -v -cl 10

The startup sequence opens https://www.chess.com/play/ in a new Chrome Incognito window. OpenCV locates Play Online and the time control menu. The application selects the requested interval, verifies the visible selection and clicks Start Game. Authentication takes place within that window, which must remain visible during operation.

With -cl enabled, result detection interrupts move delivery and locates New X min. The detector recognises You Won, colour win boxes and draw results. The next game begins with a new orientation check and opening synchronisation. A bare -cl retains the selected time control. The -ci option selects the initial interval without enabling another game after the result.

P pauses or resumes execution. Ctrl+C in PowerShell stops the process. The -v option records board readings and engine decisions alongside sent clicks and confirmed moves.

.\.venv\Scripts\moduscv.exe -h

-h = Show help and exit.
-c PATH = Load a configuration file. The default is this project's config.yaml.
-l = Open Chess.com in a new Chrome Incognito window. This is the default.
-nl = Attach to an existing Chrome window.
-t TEXT = Match an existing window by text in its title. The default is chess.com.
-e NUMBER = Override CEE's player rating from 0 to 5000. The configured rating applies when omitted.
-d NUMBER = Override CEE's depth limit with an integer from 1 to 99.
-s PRESET = Select CEE's fast, standard, deep or maximum search preset.
-ml NUMBER = Override the minimum engine search time in milliseconds.
-mh NUMBER = Override the maximum engine search time in milliseconds.
-ca NUMBER = Request 1 to 384 candidate moves. The default is 4.
-gc NUMBER = Select the older grade priority rule with a Good move probability from 0 to 1. Without this option, CEE uses the configured grade percentages.
-dl NUMBER = Set the minimum reaction delay in milliseconds when opponent speed is unavailable or automatic speed control is disabled. The default is 350.
-dh NUMBER = Set the maximum reaction delay in milliseconds when opponent speed is unavailable or automatic speed control is disabled. The default is 2200.
-fl NUMBER = Set White's minimum first move reaction target in milliseconds. The default is 300.
-fh NUMBER = Set White's maximum first move reaction target in milliseconds. The default is 500.
-m = Enable automatic opponent speed matching. This is already enabled by default.
-sw NUMBER = Set the number of recent opponent move times retained for speed estimation. The minimum is 1 and the default is 6.
-ns = Disable automatic opponent speed control.
-j NUMBER = Set the click offset fraction within a square. The valid interval is 0 <= value < 0.25. The default is 0.08.
-sp NUMBER = Set the pause between the source and destination clicks in milliseconds. The default is 140.
-cl MINUTES = Select 1, 3 or 10 minute games and start another game after each result. Omit MINUTES to retain the selected interval.
-ci MINUTES = Select a 1, 3 or 10 minute initial game without enabling another game after the result.
-v = Enable detailed logs.

The following command selects three minute games with a depth ceiling of 12.

.\.venv\Scripts\moduscv.exe -v -cl 3 -d 12

For three minute games using CEE's standard preset, select preset mode instead.

.\.venv\Scripts\moduscv.exe -v -cl 3 -s standard

The -d and -s options select different search modes and cannot be combined. Explicit depth mode also applies the configured time cap. A strength preset determines its own search budget and candidate count.

The capture setting in config.yaml selects frame acquisition. capture: stream uses Windows Graphics Capture to deliver Chrome frames to OpenCV. Only a new frame sequence counts as additional move evidence, so repeated reads of the same cached frame cannot satisfy move stability checks. capture: screenshot uses MSS to sample the visible Chrome window one frame at a time. Both paths feed the same board interpretation and move controls.

The two move_time_ms values in config.yaml are 300 and 600. For each new position, the application samples a whole number of milliseconds within that interval. Configuration requires 1 <= minimum <= maximum <= 600000. Equal endpoints produce a fixed budget. The -ml and -mh options override their respective endpoints for a single run. If the YAML setting is absent, the range defaults to 300 to 600 milliseconds.

The supplied CEE configuration uses engine.name: cee and engine.cee.elo: 2800. Search controls are engine.cee.depth_limit: 16 and engine.cee.strength: null. Explicit search stops when its depth ceiling or time limit is reached. CEE classification receives the same search settings for the position, although grading candidates can perform additional work. The configured search time is not an end to end move latency limit.

The CEE process loads models/cee/uci-bridge.js through Node.js. That bridge loads models/cee/explanation-engine.js and models/cee/explanation-engine.wasm. RUN_SEARCH returns candidate evaluations, after which classification supplies move grades. The bundled CEE reports Torch search. EvalSourceEngine=Komodo names an evaluation source and does not establish that a separate Komodo search backend is available.

I treat CEE's player rating as metadata. Its effect on search strength is unverified, so depth and time provide the explicit search controls.

Preset mode requires engine.cee.depth_limit to be null and engine.cee.strength to be fast, standard, deep or maximum. The -d or -s option overrides the configured mode for one run.

I control move grade selection through engine.cee.grade_probabilities. The supplied ranges are Best 10 to 18, GreatFind 6 to 12, Excellent 18 to 24, Brilliant 10 to 18 and Good 36 to 48. For each position, the selector draws percentages within these ranges with a total of 100. It then samples a grade and uses the first candidate bearing that grade. When a grade has no candidate, its weight is redistributed across the available grades.

The lower endpoints must total no more than 100, and the upper endpoints must total at least 100. Book moves and forced replies remain eligible when none of the five configured grades appears. If the initial candidates have no usable grade, the application checks up to eight additional legal moves. A continued failure produces a position and grade diagnostic. The -gc option selects the older grade priority rule for that run.

With engine.name set to maia3, the application loads models/maia3. self_elo and opponent_elo specify the ratings used to predict move choices. Maia3 ranks legal moves through one ONNX inference pass. It does not consume the search time budget or provide CEE grades. The model manifest lists its licence as AGPL 3.0, with the licence text in models/maia3/LICENSE-AGPL-3.0.txt.

Komodo requires engine.name to be komodo and engine.komodo.executable to identify its UCI executable. Startup checks the file and engine identity before sending the configured move time budget.

Position tracking begins after a clear opening has been recognised. During play, the tracker waits for stable observations when pieces animate. Before delivering the first click, the loop checks whether the board still matches the analysed position. A move is committed only after a matching observation. If the controlled move and an opponent reply occur between clear frames, the recovery path can reconcile both from a later stable board.

Automatic speed control measures the opponent's response time and targets a move approximately 10 seconds sooner. A response under 10 seconds introduces no reaction delay. Engine processing and visual confirmation still consume time, so this target does not guarantee a 10 second lead. The -ns option selects the configured reaction delay range instead.

For pawn promotion, OpenCV identifies the queen selection and checks the resulting position. Piece references from known board positions support recognition of an opponent's promoted piece. An unreadable frame is rejected without changing the tracked position. Persistent invalid tile readings or unmatched board changes produce a diagnostic after 10 active seconds. A pending move that leaves the board unchanged can be retried. A pending queen promotion has a separate 15 second confirmation deadline. Paused time does not count towards these deadlines.

When CEE stops responding, the application restarts the process and retries the request once. A second failure is reported. Empty or illegal engine output also has a retry limit. The diagnostic identifies the position or affected squares, allowing the screen state to be checked before another run.

Attachment through -nl requires the intended Chess.com window to be available. Messages such as no board or waiting for a clear opening position indicate that the detector has not accepted the current view. The whole board must be visible. A detected result box blocks move delivery and, with -cl enabled, permits the new game click.

Development testing requires the regression suite and its image fixtures. From a development checkout containing those files, run:

.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q

The suite covers startup recognition and board geometry, with cases for move recovery and promotions. Configuration tests check engine selection and invalid settings. Protocol analysis is in docs/cee-investigation.md. Live match validation also depends on browser visibility and capture quality.
