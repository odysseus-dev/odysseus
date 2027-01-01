// ── Phase detection (mirrors Python _parse_serve_phase in cookbook_helpers.py) ──
// Both run the cases in tests/fixtures/serve_phase_cases.json.
// First lines llama-server writes while it reads the model.
const MODEL_LOADING = /load_model:|llama_model_loader|llama_adapter_lora|build_info:/;
// Once llama.cpp is in place, the lines about getting it no longer describe the server.
const LLAMA_CPP_IN_PLACE = /Installed\s+the\s+official\s+llama\.cpp\s+build|Using\s+the\s+llama\.cpp\s+build/;

export function _parseServePhase(snapshot) {
  if (!snapshot) return {};
  snapshot = snapshot.split(LLAMA_CPP_IN_PLACE).pop();
  // Strip newlines so tmux line-wrapping doesn't break regex matching
  const flat = snapshot.replace(/\s+/g, ' ');
  // Cookbook only checked this model: the Ollama container keeps serving it.
  if (/Ollama sidecar model is available/i.test(flat)) return { phase: 'ready', status: 'ready' };
  // Whatever it said before, a server that exited is not up.
  if (/=== Process exited with code/i.test(flat)) return {};
  const loadMatches = [...flat.matchAll(/Loading safetensors.*?(\d+)%/g)];
  // "Downloading (incomplete total...)" tracks real aggregate bytes; prefer it
  // over "Fetching N files" which only counts fully-closed files and lags badly
  // with parallel chunks (often sits at 0/N for most of the run).
  const downloadingMatches = [...flat.matchAll(/Downloading.*?(\d+)%/g)];
  const fetchingMatches = [...flat.matchAll(/Fetching.*?(\d+)%/g)];
  const dlMatches = downloadingMatches.length ? downloadingMatches : fetchingMatches;
  // "Avg generation throughput: X tokens/s, Running: N reqs"
  const tpsMatches = [...flat.matchAll(/(?:Avg )?generation throughput:\s*([\d.]+)\s*tokens\/s.*?Running:\s*(\d+)\s*reqs/g)];

  // Throughput FIRST — its log line contains "GPU KV cache usage" which would
  // otherwise false-match the warmup check
  if (tpsMatches.length) {
    const m = tpsMatches[tpsMatches.length - 1];
    const tps = parseFloat(m[1]);
    const reqs = parseInt(m[2]);
    return {
      phase: reqs > 0 ? `${m[1]} tok/s` : 'idle',
      status: 'ready',
      tps,
      reqs,
    };
  }
  if (flat.includes('Application startup complete')) {
    return { phase: 'ready', status: 'ready' };
  }
  if (/Ollama API ready on port\s+\d+/i.test(flat)) {
    return { phase: 'ready', status: 'ready' };
  }
  // HTTP access logs (e.g. GET /v1/models 200 OK) mean the server is up
  if (/(?:GET|POST)\s+\/[^\s]*\s+HTTP\/[\d.]+"\s*\d{3}/.test(flat)) {
    return { phase: 'idle', status: 'ready' };
  }
  // llama.cpp logs "slot" lines for each request, and its speed while it writes.
  if (flat.includes(' slot ') || flat.includes('all slots are idle')) {
    const speeds = [...flat.matchAll(/\btg = ([\d.]+) t\/s/g)];
    const speed = speeds[speeds.length - 1];
    if (speed && speed.index > flat.lastIndexOf(' slot release:')) {
      return { phase: `${speed[1]} tok/s`, status: 'ready', tps: parseFloat(speed[1]) };
    }
    return { phase: 'idle', status: 'ready' };
  }
  if (/\blistening on https?:\/\//i.test(flat)) {
    return { phase: 'ready', status: 'ready' };
  }
  if (/load_model: loading model/i.test(flat)) {
    return { phase: 'loading model', status: 'running' };
  }
  const llamaBuildMatches = [...flat.matchAll(/\[\s*(\d{1,3})%\]\s*(?:Building|Linking)/gi)];
  if (llamaBuildMatches.length) {
    const pct = Math.min(100, parseInt(llamaBuildMatches[llamaBuildMatches.length - 1][1], 10));
    return { phase: `building llama.cpp ${pct}%`, status: 'running', pct };
  }
  if (/Native llama-server not found|building from source/i.test(flat)
      && !/Installed the official llama\.cpp build|Using the llama\.cpp build/i.test(flat)) {
    if (/Cloning into ['"]?llama\.cpp/i.test(flat) && !/Receiving objects:\s*100%/i.test(flat)) {
      return { phase: 'cloning llama.cpp', status: 'running' };
    }
    if (/Configuring incomplete|CMake Error/i.test(flat)) {
      return {};
    }
    if (/CMAKE_BUILD_TYPE|Detecting CXX|Found Threads|Including CPU backend|CUDA nvcc found|building llama-server/i.test(flat)) {
      return { phase: 'configuring llama.cpp', status: 'running' };
    }
    if (/from source/i.test(flat)) return { phase: 'building llama.cpp', status: 'running' };
    const fetched = [...flat.matchAll(/\[odysseus\] +(\d{1,3})%/g)];
    if (!fetched.length) return { phase: 'installing llama.cpp', status: 'running' };
    const pct = parseInt(fetched[fetched.length - 1][1], 10);
    return { phase: `installing llama.cpp ${pct}%`, status: 'running', pct };
  }
  if (flat.includes('Loading weights took')) {
    return { phase: 'initializing', status: 'running' };
  }
  // "GPU KV cache" alone (during allocation) — not "GPU KV cache usage" (runtime log)
  if (flat.includes('GPU KV cache') && !flat.includes('GPU KV cache usage')) {
    return { phase: 'warming up', status: 'running' };
  }
  if (loadMatches.length) {
    const pct = parseInt(loadMatches[loadMatches.length - 1][1]);
    return { phase: `loading ${pct}%`, status: 'running', pct };
  }
  if (dlMatches.length) {
    const pct = parseInt(dlMatches[dlMatches.length - 1][1]);
    return { phase: `downloading ${pct}%`, status: 'running', pct };
  }
  const setup = [...snapshot.matchAll(/\[odysseus\] (?:Installing (\S+)|Found prebuilt llama-server|Downloading (?:cudart-)?llama-)/g)].pop();
  if (setup && !MODEL_LOADING.test(snapshot.slice(setup.index + setup[0].length))) {
    return { phase: `installing ${setup[1] || 'llama.cpp'}`, status: 'running' };
  }
  if (MODEL_LOADING.test(snapshot)) return { phase: 'loading model', status: 'running' };
  return {};
}
