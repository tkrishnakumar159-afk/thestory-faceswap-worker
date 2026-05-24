import runpod
import json
import urllib.request
import urllib.parse
import time
import base64
import uuid
import subprocess
import os
import tempfile


def setup():
    """Symlink FaceFusion model cache to network volume so models persist across cold starts."""
    nv = "/runpod-volume"
    nv_ff = os.path.join(nv, "facefusion_assets")
    os.makedirs(nv_ff, exist_ok=True)
    ff_assets = "/facefusion/.assets"
    if os.path.isdir("/facefusion"):
        # Remove broken symlink if present
        if os.path.islink(ff_assets) and not os.path.exists(ff_assets):
            os.unlink(ff_assets)
        if not os.path.exists(ff_assets) and not os.path.islink(ff_assets):
            os.symlink(nv_ff, ff_assets)
            print("[startup] Symlinked FaceFusion assets to network volume")
        else:
            print(f"[startup] FaceFusion assets path exists: {ff_assets}")


def handler(job):
    inp = job["input"]

    # ── diagnostics ──────────────────────────────────────────────────────────
    if inp.get("action") == "diagnostics":
        result = {}
        nv = "/runpod-volume"
        result["facefusion_dir"] = os.path.isdir("/facefusion")
        ff_assets = "/facefusion/.assets"
        result["assets_link"] = os.path.islink(ff_assets)
        result["assets_exists"] = os.path.exists(ff_assets)
        nv_ff = os.path.join(nv, "facefusion_assets")
        result["nv_assets"] = os.listdir(nv_ff) if os.path.isdir(nv_ff) else "missing"
        try:
            r = subprocess.run(
                ["python", "/facefusion/facefusion.py", "--version"],
                capture_output=True, text=True, timeout=15, cwd="/facefusion"
            )
            result["facefusion_version"] = (r.stdout + r.stderr).strip()
        except Exception as e:
            result["facefusion_version_error"] = str(e)
        try:
            r2 = subprocess.run(["curl", "--version"], capture_output=True, text=True)
            result["curl"] = r2.stdout.split("\n")[0]
        except Exception:
            result["curl"] = "not found"
        return result

    # ── facefusion_help ───────────────────────────────────────────────────────
    if inp.get("action") == "facefusion_help":
        subcommand = inp.get("subcommand", "headless-run")
        r = subprocess.run(
            ["python", "/facefusion/facefusion.py", subcommand, "--help"],
            capture_output=True, text=True, timeout=30, cwd="/facefusion"
        )
        return {"rc": r.returncode, "output": (r.stdout + r.stderr).strip()}

    # ── download_facefusion_models ────────────────────────────────────────────
    if inp.get("action") == "download_facefusion_models":
        print("[models] Running FaceFusion force-download...")
        r = subprocess.run(
            ["python", "/facefusion/facefusion.py", "force-download"],
            capture_output=True, text=True, timeout=1800, cwd="/facefusion"
        )
        output = (r.stdout + r.stderr).strip()
        for line in output.splitlines():
            if line:
                print(f"[ff-download] {line}")
        return {"rc": r.returncode, "output": output[-3000:]}

    # ── face_swap_video ───────────────────────────────────────────────────────
    if inp.get("action") == "face_swap_video":
        import gc
        video_url    = inp.get("video_url")
        to_face_b64  = inp.get("to_face")
        upload_url   = inp.get("upload_url")
        storage_path = inp.get("storage_path", "face_swap_output.mp4")
        swapper_model  = inp.get("swapper_model",  "inswapper_128")
        enhancer_model = inp.get("enhancer_model", None)   # None = skip enhancer (preserves cartoon style)
        execution      = inp.get("execution",      "cpu")

        if not video_url or not to_face_b64 or not upload_url:
            raise ValueError("face_swap_video requires video_url, to_face, upload_url")

        # Write source face to temp file
        raw_b64    = to_face_b64.split(",")[-1]
        face_bytes = base64.b64decode(raw_b64)
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tf.write(face_bytes)
            face_path = tf.name

        # Download source video
        print("[face-swap] Downloading video...")
        req = urllib.request.Request(video_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=300) as r:
            video_bytes = r.read()
        print(f"[face-swap] Downloaded {len(video_bytes):,} bytes")
        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as tf:
            tf.write(video_bytes)
            src_path = tf.name
        out_mp4 = src_path.replace(".mp4", "_ff_out.mp4")

        try:
            processors = ["face_swapper"]
            if enhancer_model:
                processors += ["face_enhancer"]

            cmd = [
                "python", "-u", "/facefusion/facefusion.py", "headless-run",
                "--source-paths",            face_path,
                "--target-path",             src_path,
                "--output-path",             out_mp4,
                "--processors",              *processors,
                "--face-swapper-model",      swapper_model,
                "--face-swapper-pixel-boost","512x512",
                "--execution-providers",     execution,
                "--face-detector-model",     "retinaface",
                "--face-selector-mode",      "one",
                "--face-mask-types",         "box", "region",
                "--output-video-encoder",    "libx264",
                "--output-video-preset",     "veryfast",
                "--output-video-quality",    "80",
                "--video-memory-strategy",   "tolerant",
                "--log-level",               "info",
            ]
            if enhancer_model:
                cmd += ["--face-enhancer-model", enhancer_model, "--face-enhancer-blend", "80"]
            print(f"[face-swap] {swapper_model} + enhancer={enhancer_model or 'none'} on {execution}")
            proc = subprocess.run(cmd, capture_output=True, text=True, cwd="/facefusion")
            combined = (proc.stdout + proc.stderr).strip()
            for line in combined.splitlines():
                if line:
                    print(f"[ff] {line}")

            if proc.returncode != 0:
                raise RuntimeError(f"FaceFusion exit {proc.returncode}:\n{combined[-3000:]}")
            if not os.path.exists(out_mp4):
                raise RuntimeError(f"FaceFusion produced no output.\n{combined[-2000:]}")

            # Upload to Firebase via signed URL
            with open(out_mp4, "rb") as f:
                out_bytes = f.read()
            print(f"[face-swap] Uploading {len(out_bytes):,} bytes -> {storage_path}")
            ureq = urllib.request.Request(upload_url, data=out_bytes, method="PUT")
            ureq.add_header("Content-Type", "video/mp4")
            ureq.add_header("Content-Length", str(len(out_bytes)))
            urllib.request.urlopen(ureq, timeout=600)
            print("[face-swap] Upload complete")
            return {"status": "done", "storage_path": storage_path,
                    "swapper": swapper_model, "enhancer": enhancer_model or "none"}
        finally:
            gc.collect()
            for p in [face_path, src_path, out_mp4]:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass

    # ── face_swap_image ───────────────────────────────────────────────────────
    if inp.get("action") == "face_swap_image":
        import gc
        image_url      = inp.get("image_url")
        to_face_b64    = inp.get("to_face")
        upload_url     = inp.get("upload_url")
        storage_path   = inp.get("storage_path", "face_swap_output.jpg")
        swapper_model  = inp.get("swapper_model",  "inswapper_128")
        enhancer_model = inp.get("enhancer_model", None)
        execution      = inp.get("execution",      "cpu")

        if not image_url or not to_face_b64 or not upload_url:
            raise ValueError("face_swap_image requires image_url, to_face, upload_url")

        raw_b64    = to_face_b64.split(",")[-1]
        face_bytes = base64.b64decode(raw_b64)
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tf.write(face_bytes)
            face_path = tf.name

        print("[face-swap-image] Downloading image...")
        req = urllib.request.Request(image_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=300) as r:
            image_bytes = r.read()
        print(f"[face-swap-image] Downloaded {len(image_bytes):,} bytes")
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tf.write(image_bytes)
            src_path = tf.name
        out_jpg = src_path.replace(".jpg", "_out.jpg")

        try:
            processors = ["face_swapper"]
            if enhancer_model:
                processors += ["face_enhancer"]

            cmd = [
                "python", "-u", "/facefusion/facefusion.py", "headless-run",
                "--source-paths",            face_path,
                "--target-path",             src_path,
                "--output-path",             out_jpg,
                "--processors",              *processors,
                "--face-swapper-model",      swapper_model,
                "--face-swapper-pixel-boost","512x512",
                "--execution-providers",     execution,
                "--face-detector-model",     "retinaface",
                "--face-selector-mode",      "one",
                "--face-mask-types",         "box", "region",
                "--log-level",               "info",
            ]
            if enhancer_model:
                cmd += ["--face-enhancer-model", enhancer_model, "--face-enhancer-blend", "80"]

            print(f"[face-swap-image] {swapper_model} + enhancer={enhancer_model or 'none'} on {execution}")
            proc = subprocess.run(cmd, capture_output=True, text=True, cwd="/facefusion")
            combined = (proc.stdout + proc.stderr).strip()
            for line in combined.splitlines():
                if line:
                    print(f"[ff] {line}")

            if proc.returncode != 0:
                raise RuntimeError(f"FaceFusion exit {proc.returncode}:\n{combined[-3000:]}")
            if not os.path.exists(out_jpg):
                raise RuntimeError(f"FaceFusion produced no output.\n{combined[-2000:]}")

            with open(out_jpg, "rb") as f:
                out_bytes = f.read()
            print(f"[face-swap-image] Uploading {len(out_bytes):,} bytes -> {storage_path}")
            ureq = urllib.request.Request(upload_url, data=out_bytes, method="PUT")
            ureq.add_header("Content-Type", "image/jpeg")
            ureq.add_header("Content-Length", str(len(out_bytes)))
            urllib.request.urlopen(ureq, timeout=300)
            print("[face-swap-image] Upload complete")
            return {"status": "done", "storage_path": storage_path,
                    "swapper": swapper_model, "enhancer": enhancer_model or "none"}
        finally:
            gc.collect()
            for p in [face_path, src_path, out_jpg]:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except Exception:
                    pass

    return {"error": f"Unknown action: {inp.get('action')}"}


setup()
runpod.serverless.start({"handler": handler})
