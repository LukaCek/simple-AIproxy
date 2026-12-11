"""Read the actual public multi-architecture GHCR release, not Actions cache.

Only fixed registry endpoints and digest-verified descriptors are accepted.
No Docker socket, credentials, worker payloads or host commands.
"""
import asyncio
import hashlib
import json
import re
import httpx

REGISTRY="https://ghcr.io"
REPOSITORY="lukacek/simple-aiproxy-worker"
BASE=f"{REGISTRY}/v2/{REPOSITORY}"
INDEX_ACCEPT="application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json"
MANIFEST_ACCEPT="application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json"
MAX_METADATA=2*1024*1024

class ReleaseMetadataError(RuntimeError):
    pass

def digest(value):
    if not isinstance(value,str) or not re.fullmatch(r"sha256:[0-9a-f]{64}",value):
        raise ReleaseMetadataError("invalid_digest")
    return value

async def _json(client,url,headers,expected=None):
    async with client.stream("GET",url,headers=headers) as response:
        response.raise_for_status()
        parts=[]
        size=0
        async for part in response.aiter_bytes():
            size+=len(part)
            if size>MAX_METADATA:
                raise ReleaseMetadataError("metadata_too_large")
            parts.append(part)
        body=b"".join(parts)
    if expected and "sha256:"+hashlib.sha256(body).hexdigest()!=expected:
        raise ReleaseMetadataError("digest_mismatch")
    value=json.loads(body)
    if not isinstance(value,dict):
        raise ReleaseMetadataError("invalid_metadata")
    return value

async def published_revision(client):
    token=await _json(client,REGISTRY+"/token?service=ghcr.io&scope=repository%3A"+REPOSITORY+"%3Apull",{"Accept":"application/json"})
    token=token.get("token")
    if not isinstance(token,str) or not 1<=len(token)<=8192 or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*",token):
        raise ReleaseMetadataError("invalid_registry_token")
    headers={"Authorization":"Bearer "+token,"Cache-Control":"no-cache","Pragma":"no-cache"}
    index=await _json(client,BASE+"/manifests/latest",{**headers,"Accept":INDEX_ACCEPT})
    manifests=index.get("manifests")
    if not isinstance(manifests,list):
        raise ReleaseMetadataError("missing_index")
    found={}
    for entry in manifests:
        if not isinstance(entry,dict):
            continue
        platform=entry.get("platform")
        if not isinstance(platform,dict) or platform.get("os")!="linux":
            continue
        arch=platform.get("architecture")
        if arch not in ("amd64","arm64"):
            continue
        if arch in found:
            raise ReleaseMetadataError("duplicate_platform")
        found[arch]=digest(entry.get("digest"))
    if set(found)!={"amd64","arm64"}:
        raise ReleaseMetadataError("missing_platform")
    revisions=set()
    for arch,md in sorted(found.items()):
        manifest=await _json(client,BASE+"/manifests/"+md,{**headers,"Accept":MANIFEST_ACCEPT},md)
        config=manifest.get("config")
        if not isinstance(config,dict):
            raise ReleaseMetadataError("missing_config")
        cd=digest(config.get("digest"))
        image=await _json(client,BASE+"/blobs/"+cd,headers,cd)
        if image.get("architecture")!=arch or image.get("os")!="linux":
            raise ReleaseMetadataError("platform_mismatch")
        settings=image.get("config")
        env=settings.get("Env") if isinstance(settings,dict) else None
        if not isinstance(env,list):
            raise ReleaseMetadataError("missing_revision")
        matches=[v.partition("=")[2] for v in env if isinstance(v,str) and v.startswith("WORKER_BUILD_REVISION=")]
        if len(matches)!=1 or not re.fullmatch(r"[0-9a-f]{40}",matches[0]):
            raise ReleaseMetadataError("invalid_revision")
        revisions.add(matches[0])
    if len(revisions)!=1:
        raise ReleaseMetadataError("revision_mismatch")
    return revisions.pop()

async def fetch_revision():
    # HTTPX removes Authorization on cross-origin blob redirects. The only
    # redirect origin is the fixed trusted registry; no user-supplied URLs.
    async with asyncio.timeout(30):
        async with httpx.AsyncClient(timeout=10,follow_redirects=True,max_redirects=3) as client:
            return await published_revision(client)
