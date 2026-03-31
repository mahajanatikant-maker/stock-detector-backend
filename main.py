from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import anthropic
import httpx
import base64
import os
import re
import json
import asyncio
from urllib.parse import urlparse

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

STOCK_DOMAINS = [
    {"domain": "shutterstock.com", "name": "Shutterstock", "link": "https://www.shutterstock.com"},
    {"domain": "gettyimages.com", "name": "Getty Images", "link": "https://www.gettyimages.com"},
    {"domain": "istockphoto.com", "name": "iStock", "link": "https://www.istockphoto.com"},
    {"domain": "alamy.com", "name": "Alamy", "link": "https://www.alamy.com"},
    {"domain": "freepik.com", "name": "Freepik", "link": "https://www.freepik.com"},
    {"domain": "depositphotos.com", "name": "Depositphotos", "link": "https://www.depositphotos.com"},
    {"domain": "unsplash.com", "name": "Unsplash", "link": "https://unsplash.com"},
    {"domain": "pexels.com", "name": "Pexels", "link": "https://www.pexels.com"},
    {"domain": "pixabay.com", "name": "Pixabay", "link": "https://pixabay.com"},
    {"domain": "stock.adobe.com", "name": "Adobe Stock", "link": "https://stock.adobe.com"},
    {"domain": "dreamstime.com", "name": "Dreamstime", "link": "https://www.dreamstime.com"},
    {"domain": "123rf.com", "name": "123RF", "link": "https://www.123rf.com"},
]

PERSONAL_DOMAINS = ["instagram.com", "facebook.com", "twitter.com", "x.com", "linkedin.com"]

def check_domain(url):
    try:
        hostname = urlparse(url).hostname.replace("www.", "")
        for s in STOCK_DOMAINS:
            if s["domain"] in hostname:
                return {"is_stock": True, "source": s}
        is_personal = any(d in hostname for d in PERSONAL_DOMAINS)
        return {"is_stock": False, "is_personal": is_personal, "hostname": hostname}
    except:
        return {"is_stock": False, "hostname": ""}

async def reverse_image_search(image_url: str, serp_key: str):
    params = {"engine": "google_lens", "url": image_url, "api_key": serp_key}
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.get("https://serpapi.com/search", params=params)
        res.raise_for_status()
        data = res.json()
    matches = []
    for m in (data.get("visual_matches") or [])[:8]:
        try:
            hostname = urlparse(m.get("link", "")).hostname.replace("www.", "")
            stock = next((s for s in STOCK_DOMAINS if s["domain"] in hostname), None)
            matches.append({
                "url": m.get("link"), "title": m.get("title", ""),
                "hostname": hostname, "thumbnail": m.get("thumbnail"),
                "is_stock": bool(stock),
                "stock_name": stock["name"] if stock else None,
                "stock_link": stock["link"] if stock else None,
            })
        except:
            pass
    return matches

async def analyze_with_claude(image_url: str, domain_info: dict, serp_matches: list, anthropic_key: str):
    serp_ctx = ""
    if serp_matches:
        # ✅ Fixed nested f-string
        lines = []
        for m in serp_matches[:5]:
            stock_text = f" [STOCK: {m['stock_name']}]" if m.get("is_stock") else ""
            lines.append(f"- {m['hostname']}{stock_text}: {m.get('title', '')}")
        serp_ctx = "Google Lens found:\n" + "\n".join(lines)
    else:
        serp_ctx = "Google Lens found no strong matches."

    personal_hint = "Image is from personal/social media. Only flag stock if very obvious." if domain_info.get("is_personal") else ""

    system = f"""You detect stock vs authentic food images for a food-tech platform.
{serp_ctx}
{personal_hint}
Stock: perfect lighting, white/gradient bg, watermarks, overly-styled.
Authentic: natural light, real-world bg, imperfections, personal context.
Respond ONLY as JSON (no markdown):
{{"verdict":"STOCK" or "NOT_STOCK","confidence":0-100,"reasons":["...","...","..."],"visual_cues":"one sentence","reference_link":"url or null"}}"""

    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
            r = await client.get(image_url, headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            ct = r.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            if ct not in ["image/jpeg", "image/png", "image/gif", "image/webp"]:
                ct = "image/jpeg"
            img_data = base64.standard_b64encode(r.content).decode()
        image_source = {"type": "base64", "media_type": ct, "data": img_data}
    except:
        image_source = {"type": "url", "url": image_url}

    client = anthropic.Anthropic(api_key=anthropic_key)
    msg = client.messages.create(
        model="claude-opus-4-5",
        max_tokens=800,
        system=system,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": image_source},
            {"type": "text", "text": f"Analyze: {image_url}"},
        ]}],
    )
    text = "".join(b.text for b in msg.content if hasattr(b, "text"))
    return json.loads(re.sub(r"```json|```", "", text).strip())

async def analyze_one(url: str, anthropic_key: str, serp_key: str):
    d = check_domain(url)
    if d.get("is_stock") and d.get("source"):
        s = d["source"]
        return {"verdict": "STOCK", "confidence": 99, "reasons": [f"URL is from {s['name']}, a known stock platform"],
                "visual_cues": f"Domain match: {s['name']}", "reference_link": s["link"],
                "source_name": s["name"], "method": "domain", "serp_matches": []}

    serp_matches = []
    try:
        serp_matches = await reverse_image_search(url, serp_key)
    except Exception as e:
        print(f"SerpAPI failed: {e}")

    serp_stock = next((m for m in serp_matches if m["is_stock"]), None)
    ai = await analyze_with_claude(url, d, serp_matches, anthropic_key)

    if serp_stock:
        return {**ai, "verdict": "STOCK", "confidence": max(ai.get("confidence", 0), 90),
                "method": "serp+vision", "serp_matches": serp_matches,
                "reference_link": serp_stock["stock_link"] or ai.get("reference_link"),
                "source_name": serp_stock["stock_name"], "is_personal": d.get("is_personal", False)}

    return {**ai, "method": "serp+vision" if serp_matches else "vision",
            "serp_matches": serp_matches, "is_personal": d.get("is_personal", False)}


class AnalyzeReq(BaseModel):
    url: str
    anthropic_key: str
    serp_key: str

class BulkReq(BaseModel):
    urls: list[str]
    anthropic_key: str
    serp_key: str


@app.get("/")
def root():
    return {"status": "Stock Detector API running"}

@app.get("/health")
def health():
    return {"status": "ok"}

@app.post("/analyze")
async def analyze(req: AnalyzeReq):
    if not req.url.strip():
        raise HTTPException(400, "URL required")
    return await analyze_one(req.url.strip(), req.anthropic_key, req.serp_key)

@app.post("/analyze/bulk")
async def analyze_bulk(req: BulkReq):
    urls = [u.strip() for u in req.urls if u.strip().startswith("http")]
    if not urls:
        raise HTTPException(400, "No valid URLs")
    results = await asyncio.gather(*[
        analyze_one(u, req.anthropic_key, req.serp_key) for u in urls
    ], return_exceptions=True)
    output = []
    for url, result in zip(urls, results):
        if isinstance(result, Exception):
            output.append({"url": url, "status": "error", "error": str(result)})
        else:
            output.append({"url": url, "status": "done", "result": result})
    return {"results": output}
