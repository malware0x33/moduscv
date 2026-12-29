#!/usr/bin/env node
// Pass UCI search and move classification requests between the browser runner
// and CEE.
const path = require("path");
const readline = require("readline");
const K = require("./explanation-engine.js");

const eng = K(path.join(__dirname, "explanation-engine.wasm"));
const classifications = [
  "UNSPECIFIED", "BOOK", "BRILLIANT", "GREAT_FIND", "BEST", "EXCELLENT",
  "GOOD", "INACCURACY", "MISTAKE", "BLUNDER", "MISSED", "FORCED",
];
classifications[20] = "TRICKY";
let apiWaiter = null;
let work = Promise.resolve();
let playerElo = 2800;
const strengths = {fast: 1, standard: 2, deep: 3, maximum: 4};

function finishApi(error, value) {
  const waiter = apiWaiter;
  if (!waiter) return;
  apiWaiter = null;
  clearTimeout(waiter.timer);
  if (error) waiter.reject(error);
  else waiter.resolve(value);
}

function onMessage(message) {
  if (typeof message === "string") {
    process.stdout.write(message + "\n");
    return;
  }
  if (apiWaiter) {
    if (message.error) {
      finishApi(new Error(String(message.error)));
    } else if (apiWaiter.kind === "retval" && Object.hasOwn(message, "retval")) {
      finishApi(null, message.retval);
    } else if (apiWaiter.kind === "proto" && message.proto && message.is_final) {
      finishApi(null, Uint8Array.from(message.proto));
    }
    return;
  }
  process.stdout.write(JSON.stringify(message) + "\n");
}

eng.onmessage = onMessage;
// Send CEE API responses through the worker global expected by the bundled
// Node loader.
global.postMessage = onMessage;

function api(call, args, kind = "retval", timeoutMs = 30000) {
  if (apiWaiter) throw new Error("another CEE API request is pending");
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => finishApi(new Error(`${call} timed out`)), timeoutMs);
    apiWaiter = {kind, resolve, reject, timer};
    const waiter = apiWaiter;
    try {
      Promise.resolve(eng.postMessage({call, args}, false, true))
        .catch(error => { if (apiWaiter === waiter) finishApi(error); });
    } catch (error) {
      if (apiWaiter === waiter) finishApi(error);
    }
  });
}

function varint(value) {
  const bytes = [];
  do {
    let byte = value & 127;
    value = Math.floor(value / 128);
    if (value) byte |= 128;
    bytes.push(byte);
  } while (value);
  return bytes;
}

function messageField(number, value) {
  return [number * 8 + 2, ...varint(value.length), ...value];
}

function intField(number, value) {
  return [number * 8, ...varint(value)];
}

function newGameRequest(fen, movetimeMs = null, multipv = 2, control = {depth: 12}) {
  const rating = intField(1, playerElo);
  const player = color => messageField(1, [
    ...intField(1, color), ...messageField(2, rating),
  ]);
  const metadata = [...player(1), ...player(2)];
  const initial = [
    ...messageField(1, metadata),
    ...messageField(4, new TextEncoder().encode(fen)),
  ];
  const settings = control?.strength
    ? messageField(9, intField(1, control.strength))
    : messageField(8, messageField(1, [
      ...(control?.depth ? intField(1, control.depth) : []),
      ...(movetimeMs !== null ? intField(3, movetimeMs) : []),
      ...intField(4, multipv),
    ]));
  const game = [...messageField(2, initial), ...messageField(3, settings)];
  return Uint8Array.from(messageField(1, game));
}

function* fields(data) {
  let offset = 0;
  const readVarint = () => {
    let value = 0;
    let scale = 1;
    while (offset < data.length) {
      const byte = data[offset++];
      value += (byte & 127) * scale;
      if (!(byte & 128)) return value;
      scale *= 128;
    }
    throw new Error("truncated CEE protobuf varint");
  };
  while (offset < data.length) {
    const tag = readVarint();
    const number = Math.floor(tag / 8);
    const wire = tag % 8;
    if (wire === 0) {
      yield [number, readVarint()];
    } else if (wire === 2) {
      const length = readVarint();
      if (offset + length > data.length) throw new Error("truncated CEE protobuf field");
      yield [number, data.subarray(offset, offset + length)];
      offset += length;
    } else if (wire === 5) {
      if (offset + 4 > data.length) throw new Error("truncated CEE protobuf field");
      yield [number, data.subarray(offset, offset + 4)];
      offset += 4;
    } else if (wire === 1) {
      if (offset + 8 > data.length) throw new Error("truncated CEE protobuf field");
      yield [number, data.subarray(offset, offset + 8)];
      offset += 8;
    } else {
      throw new Error(`unsupported CEE protobuf wire type ${wire}`);
    }
  }
}

function nestedValue(data, ...numbers) {
  let value = data;
  for (const number of numbers) {
    if (!(value instanceof Uint8Array)) throw new Error("invalid CEE protobuf nesting");
    const field = [...fields(value)].find(([fieldNumber]) => fieldNumber === number);
    if (!field) throw new Error(`CEE response is missing field ${number}`);
    value = field[1];
  }
  return value;
}

function moveFromProto(data) {
  const entries = new Map(fields(data));
  const from = entries.get(1);
  const to = entries.get(2);
  const promotion = entries.get(3) || 0;
  if (!Number.isInteger(from) || !Number.isInteger(to)
      || from < 1 || from > 64 || to < 1 || to > 64 || from === to
      || !Number.isInteger(promotion) || promotion < 0 || promotion > 4) {
    return null;
  }
  const square = value => String.fromCharCode(97 + (value - 1) % 8)
    + String(1 + Math.floor((value - 1) / 8));
  return square(from) + square(to) + ["", "n", "b", "r", "q"][promotion];
}

function fenFromBase64(encoded) {
  if (!/^[A-Za-z0-9+/]+={0,2}$/.test(encoded)) throw new Error("invalid base64 FEN");
  const decoded = Buffer.from(encoded, "base64");
  if (decoded.toString("base64") !== encoded) throw new Error("invalid base64 FEN");
  const fen = new TextDecoder("utf-8", {fatal: true}).decode(decoded);
  if (fen.split(" ").length !== 6) throw new Error("FEN must have six fields");
  return fen;
}

function parseClassifyCommand(line) {
  const parts = line.trim().split(/\s+/);
  if (parts.length < 3) throw new Error("usage: cee-classify <base64 FEN> <UCI moves...>");
  const fen = fenFromBase64(parts[1]);
  const moves = [];
  const options = new Map();
  for (const part of parts.slice(2)) {
    const option = /^(time|lines|depth|strength)=(.*)$/.exec(part);
    if (option) {
      if (options.has(option[1])) throw new Error(`duplicate ${option[1]} option`);
      options.set(option[1], option[2]);
    } else {
      moves.push(part.toLowerCase());
    }
  }
  if (!moves.length) throw new Error("cee-classify requires at least one UCI move");
  if (moves.some(move => !/^[a-h][1-8][a-h][1-8][qrbn]?$/.test(move))) {
    throw new Error("invalid UCI move");
  }
  const uniqueMoves = [...new Set(moves)];
  if (uniqueMoves.length > 64) throw new Error("too many candidate moves");
  if (!options.size) return {fen, moves: uniqueMoves, movetimeMs: null, multipv: 2, control: {depth: 12}};
  const movetimeMs = Number(options.get("time"));
  const multipv = Number(options.get("lines"));
  if (!options.has("time") || !Number.isSafeInteger(movetimeMs)
      || movetimeMs < 1 || movetimeMs > 600000) {
    throw new Error("time must be an integer from 1 to 600000");
  }
  if (!options.has("lines") || !Number.isSafeInteger(multipv)
      || multipv < 1 || multipv > 384) {
    throw new Error("lines must be an integer from 1 to 384");
  }
  if (options.has("depth") && options.has("strength")) {
    throw new Error("depth and strength select different search modes");
  }
  let control = null;
  if (options.has("depth")) {
    const depth = Number(options.get("depth"));
    if (!Number.isSafeInteger(depth) || depth < 1 || depth > 99) {
      throw new Error("depth must be an integer from 1 to 99");
    }
    control = {depth};
  } else if (options.has("strength")) {
    const strength = options.get("strength");
    if (!Object.hasOwn(strengths, strength)) {
      throw new Error("strength must be fast, standard, deep, or maximum");
    }
    control = {strength: strengths[strength]};
  }
  return {fen, moves: uniqueMoves, movetimeMs, multipv, control};
}

function parseSearchCommand(line) {
  const parts = line.trim().split(/\s+/);
  if (parts.length !== 4 && parts.length !== 5) {
    throw new Error("usage: cee-search <base64 FEN> <movetime_ms> <multipv> [depth=1..99|strength=fast|standard|deep|maximum]");
  }
  const fen = fenFromBase64(parts[1]);
  const movetimeMs = Number(parts[2]);
  const multipv = Number(parts[3]);
  if (!Number.isSafeInteger(movetimeMs) || movetimeMs < 1 || movetimeMs > 600000) {
    throw new Error("movetime_ms must be an integer from 1 to 600000");
  }
  if (!Number.isSafeInteger(multipv) || multipv < 1 || multipv > 384) {
    throw new Error("multipv must be an integer from 1 to 384");
  }
  let control = null;
  if (parts.length === 5) {
    const depth = /^depth=(\d+)$/.exec(parts[4]);
    const strength = /^strength=(fast|standard|deep|maximum)$/.exec(parts[4]);
    if (depth) {
      const value = Number(depth[1]);
      if (!Number.isSafeInteger(value) || value < 1 || value > 99) {
        throw new Error("depth must be an integer from 1 to 99");
      }
      control = {depth: value};
    } else if (strength) {
      control = {strength: strengths[strength[1]]};
    } else {
      throw new Error("control must be depth=1..99 or strength=fast|standard|deep|maximum");
    }
  }
  return {fen, movetimeMs, multipv, control};
}

function evaluationFromProto(data) {
  const entries = [...fields(data)];
  const score = entries.find(([number]) => number === 1)?.[1];
  const pv = entries.filter(([number]) => number === 2)
    .map(([, move]) => moveFromProto(move));
  // A strength preset can include an evaluation without a move. Leave it out
  // of the candidates so the first real variation stays first.
  if (!(score instanceof Uint8Array) || !pv.length || pv.some(move => !move)) return null;
  const scoreFields = new Map(fields(score));
  const chessScore = scoreFields.get(1);
  const result = {pv};
  if (Number.isInteger(scoreFields.get(2))) result.depth = scoreFields.get(2);
  if (Number.isInteger(scoreFields.get(3))) result.engine_id = scoreFields.get(3);
  if (Number.isInteger(scoreFields.get(6))) result.nodes = scoreFields.get(6);
  if (chessScore instanceof Uint8Array) {
    const value = new Map(fields(chessScore));
    // The white centipawn score uses signed ZigZag encoding.
    if (Number.isInteger(value.get(1))) {
      const n = value.get(1);
      result.score_cp_white = n % 2 ? -(n + 1) / 2 : n / 2;
    }
    if (Number.isInteger(value.get(2))) result.mate_in_white = value.get(2);
    if (Number.isInteger(value.get(3))) result.mate_in_black = value.get(3);
  }
  return result;
}

function searchResultFromProto(response) {
  const evaluations = [];
  const candidates = [];
  const seen = new Set();
  let progress = null;
  let log = null;
  for (const [number, value] of fields(response)) {
    if (number === 1 && value instanceof Uint8Array) {
      const evaluation = evaluationFromProto(value);
      if (!evaluation) continue;
      evaluations.push(evaluation);
      const first = evaluation.pv[0];
      if (!seen.has(first)) {
        candidates.push(first);
        seen.add(first);
      }
    } else if (number === 2 && value instanceof Uint8Array && value.length === 4) {
      progress = new DataView(value.buffer, value.byteOffset, 4).getFloat32(0, true);
    } else if (number === 4 && value instanceof Uint8Array) {
      log = new TextDecoder("utf-8", {fatal: true}).decode(value);
    }
  }
  // CEE returns evaluations in MultiPV rank order. The score can omit variation
  // metadata, so keep that order when choosing candidates.
  if (!candidates.length) throw new Error("CEE RUN_SEARCH returned no move");
  return {bestmove: candidates[0], candidates, evaluations, progress, log};
}

async function search(fen, movetimeMs, multipv, control) {
  let root = null;
  let feature = null;
  let cleanupError = null;
  try {
    feature = await api("CEE_NewFeature", [0, 26, newGameRequest(fen, movetimeMs, multipv, control)]);
    root = nestedValue(await api("CEE_Run", [feature], "proto"), 1, 1);
    await api("CEE_DisposeFeature", [feature]);
    feature = null;
    // Leave engine_id unset to use CEE's available internal search engine.
    // Strength and explicit search settings share one request field, and
    // strength lets CEE choose its time and line count.
    let request;
    if (control?.strength) {
      request = Uint8Array.from(messageField(3, intField(1, control.strength)));
    } else {
      const parameters = [
        ...(control?.depth ? intField(1, control.depth) : []),
        ...intField(3, movetimeMs),
        ...intField(4, multipv),
      ];
      request = Uint8Array.from(messageField(1, parameters));
    }
    feature = await api("CEE_NewFeature", [root, 29, request]);
    const timeoutMs = control?.strength
      ? 120000
      : Math.min(610000, Math.max(30000, movetimeMs + 5000));
    return searchResultFromProto(await api("CEE_Run", [feature], "proto", timeoutMs));
  } finally {
    if (feature !== null) {
      try { await api("CEE_DisposeFeature", [feature]); }
      catch (error) { cleanupError = error; }
    }
    if (root !== null) {
      try { await api("CEE_DisposeGame", [root]); }
      catch (error) { cleanupError ||= error; }
    }
    if (cleanupError) throw cleanupError;
  }
}

async function classify(fen, moves, movetimeMs = null, multipv = 2, control = {depth: 12}) {
  const labels = {};
  let root = null;
  let feature = null;
  let cleanupError = null;
  try {
    feature = await api("CEE_NewFeature", [0, 26, newGameRequest(fen, movetimeMs, multipv, control)]);
    root = nestedValue(await api("CEE_Run", [feature], "proto"), 1, 1);
    await api("CEE_DisposeFeature", [feature]);
    feature = null;
    for (const move of moves) {
      const played = await api("CEE_Play", [root, move]);
      feature = await api("CEE_NewFeature", [played, 25, new Uint8Array()]);
      const response = await api("CEE_Run", [feature], "proto");
      const grade = nestedValue(response, 1, 1);
      const label = classifications[grade];
      if (!label) throw new Error(`unknown CEE classification ${grade}`);
      labels[move] = label;
      // CEE can suggest a BEST alternative outside the search candidates.
      // The Python caller checks that move is legal.
      const alternative = [...fields(response)].find(([number]) => number === 2)?.[1];
      if (alternative instanceof Uint8Array) {
        try {
          const alternativeGrade = nestedValue(alternative, 2, 1);
          const alternativeMove = moveFromProto(nestedValue(alternative, 3));
          if (alternativeGrade === 4 && alternativeMove
              && !Object.hasOwn(labels, alternativeMove)) {
            labels[alternativeMove] = "BEST";
          }
        } catch (_) { /* An optional alternative must not discard the active grade. */ }
      }
      await api("CEE_DisposeFeature", [feature]);
      feature = null;
    }
  } finally {
    if (feature !== null) {
      try { await api("CEE_DisposeFeature", [feature]); }
      catch (error) { cleanupError = error; }
    }
    if (root !== null) {
      try { await api("CEE_DisposeGame", [root]); }
      catch (error) { cleanupError ||= error; }
    }
  }
  if (cleanupError) throw cleanupError;
  return labels;
}

function emitError(error) {
  let body = {message: String(error.message || error)};
  try {
    const detail = JSON.parse(body.message);
    if (detail && typeof detail.message === "string") {
      body = {code: detail.code || "API", message: detail.message};
    }
  } catch (_) { /* Local validation errors are plain text. */ }
  process.stdout.write(`cee-error ${JSON.stringify(body)}\n`);
}

readline.createInterface({input: process.stdin}).on("line", line => {
  if (!line.trim()) return;
  if (line === "quit" || line === "exit") process.exit(0);
  if (line === "stop" || line === "ponderhit") {
    eng.postMessage(line, false, true);
    return;
  }
  work = work.then(async () => {
    if (line.startsWith("cee-elo ") || line === "cee-elo") {
      try {
        const parts = line.trim().split(/\s+/);
        const elo = Number(parts[1]);
        if (parts.length !== 2 || !/^\d+$/.test(parts[1])
            || !Number.isSafeInteger(elo) || elo < 0 || elo > 5000) {
          throw new Error("usage: cee-elo <integer 0..5000>");
        }
        playerElo = elo;
        process.stdout.write(`cee-elo-set ${playerElo}\n`);
      } catch (error) {
        emitError(error);
      }
    } else if (line.startsWith("cee-search ") || line === "cee-search") {
      try {
        const {fen, movetimeMs, multipv, control} = parseSearchCommand(line);
        const result = await search(fen, movetimeMs, multipv, control);
        process.stdout.write(`cee-search-result ${JSON.stringify(result)}\n`);
      } catch (error) {
        emitError(error);
      }
    } else if (line.startsWith("cee-classify ") || line === "cee-classify") {
      try {
        const {fen, moves, movetimeMs, multipv, control} = parseClassifyCommand(line);
        const result = await classify(fen, moves, movetimeMs, multipv, control);
        process.stdout.write(`cee-classifications ${JSON.stringify(result)}\n`);
      } catch (error) {
        emitError(error);
      }
    } else {
      await eng.postMessage(line, false, true);
    }
  }).catch(emitError);
});
