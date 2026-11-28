// 語音辨識背景工作：用 Whisper 模型在瀏覽器裡辨識（完全在本機執行）
import { pipeline } from "https://cdn.jsdelivr.net/npm/@huggingface/transformers@3.8.1";

const SR = 16000;
const WIN = 30; // 每段 30 秒
let asr = null;
let loadedKey = "";

async function hasWebGPU() {
  try { return !!(navigator.gpu && (await navigator.gpu.requestAdapter())); }
  catch { return false; }
}

async function load(model) {
  const gpu = await hasWebGPU();
  const key = model + (gpu ? ":gpu" : ":cpu");
  if (asr && loadedKey === key) return gpu;
  const files = {};
  asr = await pipeline("automatic-speech-recognition", model, {
    device: gpu ? "webgpu" : "wasm",
    dtype: gpu ? { encoder_model: "fp32", decoder_model_merged: "q4" } : "q8",
    progress_callback: (p) => {
      if (p.status === "progress" && p.total) {
        files[p.file] = [p.loaded, p.total];
        let l = 0, t = 0;
        for (const [a, b] of Object.values(files)) { l += a; t += b; }
        postMessage({ type: "download", loaded: l, total: t });
      }
    },
  });
  loadedKey = key;
  return gpu;
}

self.onmessage = async (e) => {
  const { audio, model, language } = e.data;
  try {
    postMessage({ type: "status", text: "載入模型中（第一次使用需要下載）…" });
    const gpu = await load(model);
    postMessage({ type: "status", text: `辨識中（${gpu ? "顯示卡加速" : "CPU 模式"}）…` });

    const total = audio.length;
    const step = WIN * SR;
    for (let start = 0; start < total; start += step) {
      const piece = audio.subarray(start, Math.min(start + step, total));
      const offset = start / SR;
      const pieceDur = piece.length / SR;
      if (pieceDur < 0.3) break;
      const out = await asr(piece, {
        language: language === "auto" ? null : language,
        task: "transcribe",
        return_timestamps: true,
      });
      const segs = (out.chunks || [])
        .map((c) => {
          const [s, en] = c.timestamp;
          const st = offset + (s ?? 0);
          const ed = offset + Math.min(en ?? pieceDur, pieceDur);
          return { start: st, end: Math.max(ed, st + 0.3), text: c.text.trim() };
        })
        .filter((c) => c.text && !/^[\[(（【].*[\])）】]$/.test(c.text));
      if (!segs.length && out.text?.trim() && !/^[\[(（【].*[\])）】]$/.test(out.text.trim())) {
        segs.push({ start: offset, end: offset + pieceDur, text: out.text.trim() });
      }
      postMessage({ type: "segments", segs, done: Math.min(start + step, total) / total });
    }
    postMessage({ type: "finished" });
  } catch (err) {
    postMessage({ type: "error", text: String(err?.message || err) });
  }
};
