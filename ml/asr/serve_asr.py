"""Service ASR KwèGbaTché : MMS (facebook/mms-1b-all) + adaptateur fon affiné.

Contrat attendu par le backend (app/backend/src/ml/asr.client.js) :
    POST http://localhost:5001   (n'importe quel chemin : /, /asr, /transcribe)
    multipart/form-data : champ "audio" (webm, wav, ogg, mp3...) + champ "lang"
    Réponse JSON : {"text": "...", "lang": "fon", "confidence": 0.93, "duration_ms": 4200}
    GET /health : état du service.

Aucune dépendance en plus de torch, transformers, numpy, safetensors (déjà dans
le .venv). Le décodage audio passe par ffmpeg (sudo apt install ffmpeg) ;
sans ffmpeg, seuls les fichiers .wav sont acceptés.

Lancement :
    python ml/asr/serve_asr.py --adapter ~/kwegbatche/sortie_fon
Options : --port 5001  --langs fon,fra,yor  (une langue absente => le backend
repasse en reconnaissance simulée pour cette langue).
"""
import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import wave
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

LANGS = {"fon": "fon", "yor": "yor", "yo": "yor", "yoruba": "yor", "fr": "fra", "fra": "fra"}
MODEL = None
PROCS = {}       # code -> processor
HEADS = {}       # code -> état (adaptateur + tête) à recharger
CURRENT = {"code": None}
LOCK = threading.Lock()
HAS_FFMPEG = shutil.which("ffmpeg") is not None


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def decode_audio(data):
    """Octets audio -> float32 mono 16 kHz."""
    if HAS_FFMPEG:
        out = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", "pipe:0", "-f", "f32le", "-ac", "1", "-ar", "16000", "pipe:1"],
            input=data, capture_output=True, timeout=30,
        )
        if out.returncode == 0 and out.stdout:
            return np.frombuffer(out.stdout, np.float32).copy()
        raise ValueError("ffmpeg : " + out.stderr.decode(errors="ignore").strip()[:200])
    # Repli sans ffmpeg : WAV PCM 16 bits uniquement
    with wave.open(io.BytesIO(data)) as w:
        if w.getsampwidth() != 2:
            raise ValueError("WAV 16 bits requis sans ffmpeg")
        x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0
        if w.getnchannels() > 1:
            x = x.reshape(-1, w.getnchannels()).mean(1)
        sr = w.getframerate()
    if sr != 16000:
        n = int(len(x) * 16000 / sr)
        x = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)
    return x


def head_keys(model):
    return [k for k in model.state_dict() if "adapter" in k or k.startswith("lm_head")]


def snapshot(model):
    sd = model.state_dict()
    return {k: sd[k].detach().clone() for k in head_keys(model)}


def apply_head(code):
    import torch
    if CURRENT["code"] == code:
        return
    sd = HEADS[code]
    n, d = sd["lm_head.weight"].shape
    if MODEL.lm_head.out_features != n:
        MODEL.lm_head = torch.nn.Linear(d, n)
        MODEL.config.vocab_size = n
    MODEL.load_state_dict(sd, strict=False)
    MODEL.eval()
    CURRENT["code"] = code


def load(model_name, adapter_dir, langs):
    global MODEL
    import torch
    from transformers import AutoProcessor, Wav2Vec2ForCTC
    from safetensors.torch import load_file

    torch.set_num_threads(max(1, os.cpu_count() or 1))
    t0 = time.time()
    log(f"Chargement de {model_name}...")
    MODEL = Wav2Vec2ForCTC.from_pretrained(model_name, low_cpu_mem_usage=True).eval()
    for code in langs:
        try:
            proc = AutoProcessor.from_pretrained(model_name)
            proc.tokenizer.set_target_lang(code)
            MODEL.load_adapter(code, force_load=True)  # ajuste aussi la tête
            MODEL.config.vocab_size = MODEL.lm_head.out_features
            label = "MMS de base"
            if code == "fon" and adapter_dir:
                f = os.path.join(adapter_dir, "adapter.fon.safetensors")
                if not os.path.exists(f):
                    sys.exit(f"Adaptateur introuvable : {f}")
                sd = load_file(f)
                n, d = sd["lm_head.weight"].shape
                if n != MODEL.lm_head.out_features:
                    MODEL.lm_head = torch.nn.Linear(d, n)
                    MODEL.config.vocab_size = n
                missing = set(sd) - set(MODEL.state_dict())
                if missing:
                    sys.exit(f"Clés inattendues dans l'adaptateur : {sorted(missing)[:3]}")
                MODEL.load_state_dict(sd, strict=False)
                if os.path.exists(os.path.join(adapter_dir, "vocab.json")):
                    proc = AutoProcessor.from_pretrained(adapter_dir)
                    proc.tokenizer.set_target_lang("fon")
                label = f"adaptateur affiné {adapter_dir}"
            HEADS[code] = snapshot(MODEL)
            PROCS[code] = proc
            CURRENT["code"] = code
            log(f"Langue {code} prête ({label})")
        except SystemExit:
            raise
        except Exception as e:  # une langue en échec ne bloque pas les autres
            log(f"Langue {code} indisponible : {e}")
    if not PROCS:
        sys.exit("Aucune langue chargée.")
    # Préchauffage pour que la première vraie requête soit rapide
    first = next(iter(PROCS))
    transcribe(np.zeros(16000, np.float32), first)
    log(f"Modèle prêt en {time.time() - t0:.0f} s. Langues : {', '.join(PROCS)}")


def transcribe(audio, code):
    import torch
    proc = PROCS[code]
    with LOCK:
        apply_head(code)
        x = proc(audio, sampling_rate=16000, return_tensors="pt")
        with torch.inference_mode():
            logits = MODEL(**x).logits[0]
        probs = torch.softmax(logits.float(), -1)
        conf, ids = probs.max(-1)
    blank = proc.tokenizer.pad_token_id
    keep = ids != blank
    confidence = float(conf[keep].mean()) if bool(keep.any()) else 0.0
    text = proc.decode(ids).strip()
    return text, round(confidence, 3)


def parse_multipart(headers, body):
    ctype = headers.get("Content-Type", "")
    msg = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + ctype.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    fields, audio = {}, None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True) or b""
        if name == "audio" or part.get_filename():
            audio = payload
        elif name:
            fields[name] = payload.decode(errors="ignore").strip()
    return fields, audio


class Handler(BaseHTTPRequestHandler):
    def _json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        self._json(200, {"status": "up", "langs": list(PROCS), "ffmpeg": HAS_FFMPEG})

    def do_POST(self):
        t0 = time.time()
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n)
            if "multipart/form-data" in self.headers.get("Content-Type", ""):
                fields, audio = parse_multipart(self.headers, body)
            else:
                fields, audio = {}, body
            lang = fields.get("lang") or self.headers.get("X-Lang") or "fon"
            code = LANGS.get(lang.lower())
            if not audio:
                return self._json(400, {"error": "champ audio manquant"})
            if code not in PROCS:
                log(f"langue {lang} non chargée -> 503 (le backend passe en simulé)")
                return self._json(503, {"error": f"langue {lang} non chargée"})
            wav = decode_audio(audio)
            if len(wav) < 1600:
                return self._json(422, {"error": "audio trop court ou vide"})
            text, conf = transcribe(wav, code)
            ms = int((time.time() - t0) * 1000)
            log(f"{code} {len(wav) / 16000:.1f} s audio -> \"{text}\" (confiance {conf}, {ms} ms)")
            self._json(200, {"text": text, "lang": lang, "confidence": conf,
                             "duration_ms": ms, "model": "mms-1b-all" + ("+fon-affine" if code == "fon" else "")})
        except Exception as e:
            log(f"erreur : {e}")
            self._json(500, {"error": str(e)[:300]})


def main():
    ap = argparse.ArgumentParser(description="Service ASR MMS pour KwèGbaTché")
    ap.add_argument("--adapter", default="", help="dossier de l'adaptateur fon affiné (ex. ~/kwegbatche/sortie_fon)")
    ap.add_argument("--langs", default="fon,fra,yor", help="langues à charger, séparées par des virgules")
    ap.add_argument("--port", type=int, default=int(os.environ.get("ASR_PORT", 5001)))
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--model", default="facebook/mms-1b-all")
    args = ap.parse_args()
    langs = []
    for l in args.langs.split(","):
        c = LANGS.get(l.strip().lower())
        if c and c not in langs:
            langs.append(c)
    if not HAS_FFMPEG:
        log("ATTENTION : ffmpeg absent, seuls les .wav sont lisibles. Installer : sudo apt install ffmpeg")
    adapter = os.path.expanduser(args.adapter) if args.adapter else ""
    load(args.model, adapter, langs)
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    log(f"Service ASR à l'écoute sur http://{args.host}:{args.port}  (Ctrl+C pour arrêter)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("Arrêt du service ASR.")


if __name__ == "__main__":
    main()
