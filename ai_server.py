#!/usr/bin/env python3
"""AI 洞察代理服务 — 供离线浏览器工具调用"""
import json, logging, os
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
logger = logging.getLogger("ai-proxy")

# ── 配置 ──
API_KEY = os.environ.get("SILICONFLOW_API_KEY", "")
AI_API_BASE = "https://api.siliconflow.cn/v1/chat/completions"
AI_MODEL = "Qwen/Qwen2.5-72B-Instruct-128K"

app = FastAPI(title="AI 洞察代理")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class InsightsRequest(BaseModel):
    summary: str


@app.get("/api/health")
async def health():
    return {"status": "ok", "api_key_set": bool(API_KEY)}


@app.post("/api/ai-insights")
async def ai_insights(req: InsightsRequest):
    if not API_KEY:
        raise HTTPException(400, "SILICONFLOW_API_KEY 未配置")

    system_prompt = """你是一个资深企业经营分析师。根据提供的经营数据，生成结构化的分析洞察。
必须返回纯 JSON（无 markdown、无注释），格式如下：
{
  "swot": {
    "strengths": ["优势1", ...],
    "weaknesses": ["劣势1", ...],
    "opportunities": ["机会1", ...],
    "threats": ["威胁1", ...]
  },
  "key_findings": [
    {"title": "发现标题", "detail": "详细描述，含具体数据支撑"}
  ],
  "risks": [
    {"title": "风险标题", "detail": "风险描述"}
  ],
  "opportunities": [
    {"title": "机会标题", "detail": "建议说明"}
  ]
}

要求：
1. 每条洞察必须基于具体数据，不能空泛
2. SWOT 每条1-2句，聚焦经营层面
3. key_findings 3-5条，核心结论
4. risks 2-3条，识别真实风险
5. opportunities 2-3条，可操作建议
6. 所有内容用中文"""

    import httpx
    async with httpx.AsyncClient(timeout=60) as client:
        try:
            resp = await client.post(
                AI_API_BASE,
                headers={"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"},
                json={
                    "model": AI_MODEL,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": f"以下是经营数据汇总，请分析并返回洞察：\n\n{req.summary}"}
                    ],
                    "temperature": 0.3,
                    "max_tokens": 2048,
                    "response_format": {"type": "json_object"},
                },
            )
            resp.raise_for_status()
            data = resp.json()
            content = data["choices"][0]["message"]["content"]
            result = json.loads(content)
            return {"insights": result}
        except Exception as e:
            logger.warning(f"AI 洞察生成失败: {e}")
            raise HTTPException(502, f"AI 调用失败: {e}")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8086))
    host = os.environ.get("HOST", "0.0.0.0")
    uvicorn.run(app, host=host, port=port)
