"""Authenticated admin playground, sharing client speech routes and quota guards."""
import time
import json
import re
from fastapi import Depends, Request, UploadFile, File, Form, HTTPException
from fastapi.responses import JSONResponse

import main_impl as impl
import speech_config
import audio_speech
import audio_transcriptions as stt

ADMIN_RECORD = {"name":"admin-playground", "key":None, "playground":True}


def transcription_catalog():
    names, members = set(), set()
    with impl.config_lock:
        for p in impl.config_data.get("providers", []):
            if p.get("api_mode") != stt.AUDIO_MODE or not p.get("url"):
                continue
            if p.get("api_key_env") and not stt.transcription_headers(p).get("Authorization"):
                continue
            for model in p.get("models", []):
                if isinstance(model, str) and model.strip():
                    names.add(model)
                    members.add((p.get("name"), model))
    for name, group in stt.transcription_groups().items():
        if any(m.get("available") and (m["provider"], m["model"]) in members for m in group.get("members", [])):
            names.add(name)
    return sorted(names)


@impl.app.get("/admin/playground/audio/models", dependencies=[Depends(impl.verify_admin)])
def audio_models():
    try:
        tts = speech_config.capabilities(audio_speech._speech_snapshot())
    except ValueError:
        tts = []
    return JSONResponse({"tts": tts, "stt": transcription_catalog()}, headers={"Cache-Control":"no-store"})


@impl.app.post("/admin/playground/audio/speech", dependencies=[Depends(impl.verify_admin), Depends(stt._verify_admin_form)])
async def synthesize(request: Request):
    started = time.monotonic()
    response = await audio_speech.synthesize(request, api_key_record=ADMIN_RECORD)
    response.headers["X-Elapsed-MS"] = str(round((time.monotonic() - started)*1000))
    return response


@impl.app.post("/admin/playground/audio/transcriptions", dependencies=[Depends(impl.verify_admin), Depends(stt._verify_admin_form)])
async def transcribe(file: UploadFile = File(...), model: str = Form(...), language: str = Form("")):
    if model not in transcription_catalog():
        raise HTTPException(400, "Select a configured transcription model")
    if language and not re.fullmatch(r"[a-z]{2,3}", language):
        raise HTTPException(400, "Invalid language code")
    started = time.monotonic()
    try:
        result = await stt.audio_transcriptions(file=file, model=model, language=language or None, prompt=None,
                         response_format="json", temperature=None, api_key_record=ADMIN_RECORD)
        if not 200 <= result.status_code < 300:
            raise HTTPException(result.status_code, "Transcription provider returned an error")
        if len(result.body) > 1024*1024:
            raise HTTPException(502, "Transcription response too large")
        data = json.loads(result.body)
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            raise HTTPException(502, "Transcription provider returned an invalid response")
        return JSONResponse({"text":data["text"], "elapsed_ms":round((time.monotonic()-started)*1000)},
                            headers={"Cache-Control":"no-store"})
    except HTTPException as exc:
        # Never pass an upstream diagnostic body or secret through this UI.
        raise HTTPException(exc.status_code, "Transcription failed (HTTP %s)" % exc.status_code) from None
    except (ValueError, TypeError):
        raise HTTPException(502, "Transcription provider returned an invalid response") from None
